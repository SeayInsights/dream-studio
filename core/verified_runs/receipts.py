"""Owner-issued attestations for facts checked outside the provider workspace."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
from pathlib import Path

_KEY_BYTES = 32
_KEY_WAITS = 40  # how many times a creator waits for another issuer that is writing the key, ...
_KEY_WAIT_S = 0.05  # ... and for how long each time: two seconds in all
_SHA40 = re.compile(r"^[a-f0-9]{40}$")
_SHA64 = re.compile(r"^[a-f0-9]{64}$")
_KINDS = frozenset({"real_run", "ai_review"})


class ProtectedReceipts:
    """Sign and check exact work-order, commit and payload tuples.

    The key must live in owner storage inaccessible to the wrapped provider.
    This is an integrity check for Studio-managed isolated runs, not a defense
    against arbitrary same-user processes that can read the owner's files.
    """

    def __init__(self, owner_home: Path):
        self.owner_home = owner_home
        self.key_path = owner_home / "receipt-key-v1"

    def _read(self) -> bytes | None:
        try:
            key = self.key_path.read_bytes()
        except OSError:
            # An unavailable key cannot issue or validate a receipt.
            return None
        return key if len(key) == _KEY_BYTES else None

    def _write(self, path: Path, *, exclusive: bool) -> None:
        flags = os.O_CREAT | os.O_WRONLY | (os.O_EXCL if exclusive else os.O_TRUNC)
        fd = os.open(path, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(os.urandom(_KEY_BYTES))
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def _ensure_key(self) -> None:
        """Make sure a whole key is on disk.

        Whoever creates the file writes it a moment later, so another issuer can find it empty. It waits for the
        writer instead of reading an empty file as a broken key, and a key that stays short (a writer that died, a
        truncated file) is replaced as ``OwnerApprovals`` replaces a short key: it is no key, and it would never mend.
        """
        self.owner_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        for _ in range(_KEY_WAITS):
            if self._read() is not None:
                return
            try:
                self._write(self.key_path, exclusive=True)
                return
            except FileExistsError:
                time.sleep(_KEY_WAIT_S)
        staging = self.key_path.with_name(f"{self.key_path.name}.{os.getpid()}.tmp")
        self._write(staging, exclusive=False)
        os.replace(staging, self.key_path)

    def _key(self, *, create: bool) -> bytes | None:
        if create:
            self._ensure_key()
        return self._read()

    @staticmethod
    def _fields(
        kind: str, work_order_id: str, commit_sha: str, payload_sha256: str
    ) -> dict[str, str]:
        if (
            kind not in _KINDS
            or not work_order_id
            or not _SHA40.fullmatch(commit_sha)
            or not _SHA64.fullmatch(payload_sha256)
        ):
            raise ValueError("receipt fields are invalid")
        return {
            "version": "1",
            "kind": kind,
            "work_order_id": work_order_id,
            "commit_sha": commit_sha,
            "payload_sha256": payload_sha256,
        }

    @staticmethod
    def _message(fields: dict[str, str]) -> bytes:
        return json.dumps(fields, sort_keys=True, separators=(",", ":")).encode("utf-8")

    def issue(
        self, *, kind: str, work_order_id: str, commit_sha: str, payload_sha256: str
    ) -> dict[str, str]:
        fields = self._fields(kind, work_order_id, commit_sha, payload_sha256)
        key = self._key(create=True)
        if key is None:
            raise RuntimeError("owner receipt key cannot be read")
        return {
            **fields,
            "signature": hmac.new(key, self._message(fields), hashlib.sha256).hexdigest(),
        }

    def verify(
        self,
        receipt: object,
        *,
        kind: str,
        work_order_id: str,
        commit_sha: str,
        payload_sha256: str,
    ) -> bool:
        try:
            expected = self._fields(kind, work_order_id, commit_sha, payload_sha256)
        except ValueError:
            # Invalid fields cannot match a protected receipt.
            return False
        if not isinstance(receipt, dict) or set(receipt) != {*expected, "signature"}:
            return False
        if any(receipt.get(name) != value for name, value in expected.items()):
            return False
        signature = receipt.get("signature")
        key = self._key(create=False)
        if not isinstance(signature, str) or not _SHA64.fullmatch(signature) or key is None:
            return False
        actual = hmac.new(key, self._message(expected), hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature, actual)
