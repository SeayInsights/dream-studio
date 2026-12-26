"""Owner approval: a record that only the owner's side of Dream Studio can make, checked before any exception counts.

A duplicate-flag override or a verdict exception must be approved by the owner, not by the provider or anything that runs
inside the run. The control is a secret the run cannot read. The owner's interface (``ds verified-run approve``, work
order e35ea1de) holds a key in the Studio home, outside every run workspace; an approval is a MAC over the exact subject
approved. A provider can only reach the files its mediated tools allow (``WorkspacePolicy``: inside the workspace), so it
can neither read the key nor mint a MAC, and an approval for one subject is useless for another.

THE LIMIT, stated. This stops the provider's mediated tools. It does not stop code that runs as the owner and can read
the key file: that process *is* the owner as far as the file system can tell. A check Studio runs executes test files the
provider wrote, but in a disposable container that mounts nothing of the Studio home (``protected_checks``), so it cannot
read this key unless that boundary fails. The boundary is exercised for real only by the install check, not by the unit
tests; see ``docs/verified-runs/verification-status.md``.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import json
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

KEY_FILE = "owner-approval.key"


def _subject_hash(subject: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(subject, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


@dataclass(frozen=True)
class OwnerApproval:
    subject_hash: str
    issued_at: str
    mac: str
    approver: str = "owner"


MIN_KEY_BYTES = 16
_KEY_WAITS = 40  # how many times a creator waits for another issuer that is writing the key, ...
_KEY_WAIT_S = 0.05  # ... and for how long each time: two seconds in all


class OwnerApprovals:
    """Issue and check approvals with a key kept in ``home``, which must be outside any run workspace."""

    def __init__(self, home: Path):
        self.home = Path(home)

    @property
    def key_path(self) -> Path:
        return self.home / KEY_FILE

    def _whole_key(self) -> bytes | None:
        try:
            existing = self.key_path.read_bytes()
        except OSError:
            existing = b""  # no file, or one this account cannot read: there is no key to use
        # A key of a few bytes (or none) is one anybody can compute a valid approval with: it is no key.
        return existing if len(existing) >= MIN_KEY_BYTES else None

    def _key(self, create: bool) -> bytes | None:
        """The key, made on first use when ``create``.

        Whoever creates the file writes it a moment later, so a second owner command starting at the same instant can
        find it empty. It waits for the writer instead of replacing the file under it (which left the first command's
        approval signed with a key no longer on disk), and replaces a key that stays short, as that is a writer that
        died or a truncated file and it would never mend.
        """
        key = self._whole_key()
        if key is not None or not create:
            return key
        self.home.mkdir(parents=True, exist_ok=True)
        for _ in range(_KEY_WAITS):
            key = self._whole_key()
            if key is not None:
                return key
            try:
                # Created owner-only from the start, not written under the default umask and narrowed afterwards.
                # Windows has no owner-only mode to set; the location is what keeps the run out. ``O_EXCL``: only one
                # issuer creates the file, the others wait for it.
                fd = os.open(str(self.key_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                time.sleep(_KEY_WAIT_S)
                continue
            fresh = secrets.token_bytes(32)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(fresh)
                    handle.flush()
                    os.fsync(handle.fileno())
            except BaseException:
                self.key_path.unlink(missing_ok=True)
                raise
            return fresh
        staging = self.key_path.with_name(f"{self.key_path.name}.{os.getpid()}.tmp")
        fd = os.open(str(staging), os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(secrets.token_bytes(32))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging, self.key_path)
        return self._whole_key()

    @staticmethod
    def _mac(key: bytes, subject_hash: str, issued_at: str) -> str:
        return hmac.new(
            key, f"{subject_hash}|{issued_at}".encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def approve(self, subject: dict[str, Any]) -> OwnerApproval:
        """Called only by the owner's interface, after the owner said yes to exactly this subject."""
        key = self._key(create=True)
        assert key is not None
        digest = _subject_hash(subject)
        issued = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return OwnerApproval(digest, issued, self._mac(key, digest, issued))

    def verify(self, approval: OwnerApproval | None, subject: dict[str, Any]) -> bool:
        """True only for an approval issued with this home's key for exactly this subject."""
        if approval is None or not isinstance(approval, OwnerApproval):
            return False
        key = self._key(create=False)
        if key is None:
            return False
        if approval.subject_hash != _subject_hash(subject):
            return False
        expected = self._mac(key, approval.subject_hash, approval.issued_at)
        if not isinstance(approval.mac, str):
            return False
        # Bytes: compare_digest refuses a str with a character outside ASCII, and the file holding it is not trusted.
        return hmac.compare_digest(
            approval.mac.encode("utf-8", "replace"), expected.encode("ascii")
        )
