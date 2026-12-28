"""The evidence record of one Studio-managed run: what was asked, what the provider did, what Studio observed.

TAMPER-EVIDENT, NOT IMMUTABLE. The record is an append-only file of entries; each entry carries the hash of the one
before it, so changing or removing an entry in the middle of the file is detected when the record is read. A local file
cannot do more than that. Someone who can write the file can rewrite every entry and every hash consistently, or cut
entries off the end, and the chain will still verify. The only defence is a head hash held somewhere the writer cannot
reach (``anchor``): ``read_record(path, expected_head=...)`` then detects both. ``ChainReport`` states which of the
two it could tell, so nobody reads "ok" as "unchanged since the run".

BOUND TO THE TREE. The capture entry holds the tree hash of what the provider left behind, taken by Dream Studio after
the provider stopped. A check result carries the tree it ran against and only counts for a claim about that tree.

CLAIMS. A completion claim ("the function now rejects empty input") is stored with links to observed files (path and
content hash in the resulting tree) and to recorded check results. ``evaluate_claims`` marks a claim ``verified`` only
when it has both kinds of link and they hold, ``contradicted`` when a link is false, and ``unverified`` otherwise. A
verified claim means the files and the check are as recorded; it does not mean the claim is true.

WRITES ARE READ BACK. ``EvidenceStore.append`` returns only after reading the entry back from the file; a write that
reported success and left nothing, or something else, raises ``EvidenceWriteError`` and says so.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from core.verified_runs.filelock import exclusive
from core.verified_runs.isolation import Capture, RunWorkspace, _git_env

GENESIS = "0" * 64
_ENTRY_KEYS = frozenset(
    {"seq", "kind", "payload", "prev", "hash"}
)  # what an entry is, and so all the hash covers

KINDS = (
    "request",
    "criteria",
    "provider",
    "event_log",
    "approval",
    "egress",
    "capture",
    "check",
    "probe",
    "usage",
    "telemetry",
    "claim",
    "catalog",
    "note",
    "exception",
    "promotion",
)

# Entry kinds a run must have at least one of for the record to be complete. approval, check, claim and note may
# legitimately be absent: a run that asked for no approval has none.
REQUIRED_KINDS = ("request", "criteria", "provider", "event_log", "capture", "usage", "catalog")

CLAIM_STATUSES = ("verified", "unverified", "contradicted")

DETECTS = (
    "an entry in the record changed after it was written",
    "an entry removed from the middle of the record",
    "entries reordered or inserted",
)
CANNOT_DETECT_UNANCHORED = (
    "the whole record rewritten with every hash recomputed",
    "entries removed from the end of the record",
)


class EvidenceWriteError(Exception):
    """The store was asked to write an entry and reading it back did not show it."""


class EvidenceTampered(Exception):
    """The record does not verify; the message lists what is wrong."""


class RecordRewrittenAfterPromotion(EvidenceTampered):
    """The record stopped verifying after the target branch had already moved. The branch is NOT unchanged."""

    def __init__(self, message: str, promoted: str):
        super().__init__(message)
        self.promoted = promoted


class EvidenceTreeMismatch(Exception):
    """Evidence was presented for a tree other than the one it was recorded against."""


def _canonical(obj: Any) -> str:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_refuse
    )


def _encodable(text: str) -> str:
    """``text`` with any character UTF-8 cannot encode (a lone surrogate a provider's output can carry) made a ``?``.

    The record is written as UTF-8 and hashed over the same bytes, so such a character would stop the run with an
    encoding error after the attempt was paid for. It is recorded as a ``?``, not dropped silently with the entry.
    """
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _refuse(value: Any) -> Any:
    raise TypeError(
        f"{type(value).__name__} is not recordable evidence; convert it to plain data first"
    )


def _entry_hash(seq: int, kind: str, payload: Any, prev: str) -> str:
    body = _canonical({"seq": seq, "kind": kind, "payload": payload, "prev": prev})
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ChainReport:
    """What reading the chain showed, and what that cannot show."""

    ok: bool
    entries: int
    head: str
    problems: tuple[str, ...]
    anchored: bool
    detects: tuple[str, ...] = DETECTS
    cannot_detect: tuple[str, ...] = CANNOT_DETECT_UNANCHORED

    def statement(self) -> str:
        if not self.ok:
            return "record does not verify: " + "; ".join(self.problems)
        if self.anchored:
            return "record verifies and its head matches the anchor held outside it"
        return (
            "record verifies internally; with no anchor it cannot show that the whole record was not rewritten "
            "or that entries were not cut off the end"
        )


def verify_chain(
    path: Path, expected_head: str | None = None
) -> tuple[ChainReport, list[dict[str, Any]]]:
    """Read every entry, recompute every hash, and report. ``expected_head`` is the anchor, if the caller has one."""
    problems: list[str] = []
    entries: list[dict[str, Any]] = []
    prev = GENESIS
    if Path(path).exists():
        raw = Path(path).read_bytes().decode("utf-8", errors="replace")
        # Entries end in "\n" and a JSON string cannot hold a raw one. str.splitlines() would also cut at U+2028, U+0085
        # and similar characters that a provider's own test output can put into a payload.
        lines = raw.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        for number, line in enumerate(lines, 1):
            if not line.strip():
                problems.append(f"line {number} is blank")
                continue
            try:
                entry = json.loads(line)
                seq, kind, payload = entry["seq"], entry["kind"], entry["payload"]
                claimed_prev, claimed_hash = entry["prev"], entry["hash"]
                if not (
                    isinstance(seq, int)
                    and not isinstance(seq, bool)
                    and isinstance(kind, str)
                    and isinstance(claimed_prev, str)
                    and isinstance(claimed_hash, str)
                ):
                    raise TypeError("an entry field has the wrong type")
                if set(entry) != _ENTRY_KEYS:
                    # The hash covers seq, kind, payload and prev. Any other key is text nobody hashed, and it would
                    # be shown (``show --json``) beside the entries that were.
                    raise TypeError("an entry has a field the hash does not cover")
            except (ValueError, KeyError, TypeError, RecursionError):
                # RecursionError: a line nested past the parser's depth. It is not a readable entry either.
                problems.append(f"line {number} is not a readable entry")
                continue
            expected_seq = len(entries) + 1
            if seq != expected_seq:
                problems.append(
                    f"entry {expected_seq} is missing or out of order (line {number} says {seq})"
                )
            if claimed_prev != prev:
                problems.append(f"entry {seq} does not follow the entry before it")
            try:
                actual_hash: str | None = _entry_hash(seq, kind, payload, claimed_prev)
            except (UnicodeEncodeError, RecursionError, TypeError, ValueError):
                actual_hash = None  # text that cannot be encoded, or nested too deep to hash: not what was written
            if actual_hash != claimed_hash:
                problems.append(f"entry {seq} ({kind}) was changed after it was written")
            entries.append(entry)
            prev = claimed_hash
    anchored = expected_head is not None
    if anchored and prev != expected_head:
        problems.append(
            "the record's head does not match the anchor: the record was rewritten, extended or cut short"
        )
    report = ChainReport(not problems, len(entries), prev, tuple(problems), anchored)
    return report, entries


@contextmanager
def _append_lock(path: Path, wait_s: float = 15.0) -> Iterator[None]:
    """One writer at a time for a record. Two owner commands must not append together."""
    lock = path.with_name(path.name + ".lock")
    with exclusive(
        lock,
        wait_s,
        lambda why: EvidenceWriteError(f"the record {path.name} cannot be appended to: {why}"),
    ):
        yield


class EvidenceStore:
    """An append-only evidence file for one run."""

    def __init__(self, path: Path):
        self.path = Path(path)
        # The hash of the last entry THIS object wrote, held in memory. Code that runs on the same machine as the
        # writer (a check the provider wrote) can rewrite the file and recompute every hash; it cannot change this.
        self.written_head: str | None = None

    def head(self) -> str:
        """The hash of the last entry: the value to hold somewhere the writer cannot change (the anchor)."""
        return verify_chain(self.path)[0].head

    def append(self, kind: str, payload: Any) -> dict[str, Any]:
        if kind not in KINDS:
            raise ValueError(f"unknown evidence kind {kind!r}; known: {', '.join(KINDS)}")
        with _append_lock(self.path):
            return self._append_unlocked(kind, payload)

    def _append_unlocked(self, kind: str, payload: Any) -> dict[str, Any]:
        report, entries = verify_chain(self.path)
        if not report.ok:
            raise EvidenceTampered(
                "refusing to extend a record that does not verify: " + report.statement()
            )
        if self.written_head is not None and report.head != self.written_head:
            raise EvidenceTampered(
                "refusing to extend a record whose head is not the one this run last wrote: it was rewritten"
            )
        seq = len(entries) + 1
        entry = {
            "seq": seq,
            "kind": kind,
            "payload": json.loads(_encodable(_canonical(payload))),
            "prev": report.head,
        }
        entry["hash"] = _entry_hash(seq, kind, entry["payload"], report.head)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._write((_canonical(entry) + "\n").encode("utf-8"))
        after, stored = verify_chain(self.path)
        if not after.ok or len(stored) != seq or stored[-1].get("hash") != entry["hash"]:
            raise EvidenceWriteError(
                f"the write of entry {seq} ({kind}) reported success but reading the store back does not show it"
            )
        self.written_head = entry["hash"]
        return entry

    def _write(self, data: bytes) -> None:
        with open(self.path, "ab") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())


def record_promotion(
    store: EvidenceStore,
    *,
    outcome: str,
    tree_hash: str,
    commit: str,
    attempt: int,
    waived: dict[str, Any],
) -> dict[str, Any]:
    """Write that the target branch moved, and (first, as their own entries) each owner exception it relied on.

    ``waived`` maps a gate name to the approval that waived it. Only the approval's subject hash, issue time and approver
    are kept, never its MAC. Used by the owner's ``promote`` and by a session that promotes as it ends, so a run is
    recorded as promoted whichever way it was.
    """
    for name, approval in waived.items():
        store.append(
            "exception",
            {
                "gate": name,
                "attempt": attempt,
                "tree_hash": tree_hash,
                "subject_hash": approval.subject_hash,
                "issued_at": approval.issued_at,
                "approver": approval.approver,
            },
        )
    return store.append(
        "promotion",
        {
            "result": "promoted",
            "outcome": outcome,
            "commit": commit,
            "tree_hash": tree_hash,
            "cites_exceptions": list(waived),
        },
    )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def observe_capture(workspace: RunWorkspace, cap: Capture) -> dict[str, Any]:
    """The capture entry's payload: the tree, and the content hash of every changed file as it is in that tree.

    A file the run deleted has hash None. The hash is of the bytes git holds for the captured commit, not of the file
    on disk, so it describes the tree the evidence is bound to.
    """
    files = []
    for rel in cap.changed_files:
        done = subprocess.run(
            ["git", "cat-file", "blob", f"{cap.commit}:{rel}"],
            cwd=str(workspace.path),
            capture_output=True,
            env=_git_env(),
        )
        digest = hashlib.sha256(done.stdout).hexdigest() if done.returncode == 0 else None
        files.append({"path": rel, "sha256": digest})
    return {
        "commit": cap.commit,
        "tree_hash": cap.tree_hash,
        "base_commit": workspace.base_commit,
        "changed_files": files,
        "ignored_paths": list(cap.ignored_paths),
        "ignored_truncated": cap.ignored_truncated,
    }


def log_raw_lines(
    store: EvidenceStore, raw_lines: list[str], name: str = "raw-events.jsonl"
) -> dict[str, Any]:
    """Keep the provider's raw lines beside the record and put their hash and count in it."""
    target = store.path.with_name(name)
    data = "".join(line.rstrip("\n") + "\n" for line in raw_lines).encode("utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    if not target.exists() or target.read_bytes() != data:
        raise EvidenceWriteError(f"the raw event log {target} was written and does not read back")
    return store.append(
        "event_log",
        {"file": name, "lines": len(raw_lines), "sha256": hashlib.sha256(data).hexdigest()},
    )


def verify_event_log(record: RunRecord) -> str | None:
    """None when every raw event log beside the record is the one the record names; otherwise the reason it is not."""
    logs = record.payloads("event_log")
    if not logs:
        return "the record names no raw event log"
    for log in logs:
        target = record.path.with_name(log["file"])
        if not target.exists():
            return f"the raw event log {target.name} is missing"
        if hashlib.sha256(target.read_bytes()).hexdigest() != log["sha256"]:
            return f"the raw event log {target.name} is not the one the record hashed"
    return None


class LogArtifacts:
    """A sink for ``proc.keep_full_logs``: the whole of an output that was cut, kept beside the record and named in it.

    Each log becomes one file (``log-001-<program>.txt``) and one ``note`` entry carrying the file name, the length and
    the sha256 of the bytes written, so the marker in a cut output (``full log kept as log-001-pytest.txt``) is a
    reference the record vouches for, and ``verify_log_artifacts`` can tell if the file was removed or changed. At most
    ``MAX_FILES`` are kept per run; past that the marker says the log was not kept. A log that cannot be written is
    reported as not kept and the run goes on.
    """

    MAX_FILES = 40

    def __init__(self, store: EvidenceStore) -> None:
        self.store = store
        self.kept = 0

    def __call__(self, text: str, label: str) -> str | None:
        if self.kept >= self.MAX_FILES:
            return None
        data = text.encode("utf-8", "replace")
        name = f"log-{self.kept + 1:03d}-{label}.txt"
        target = self.store.path.with_name(name)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            if target.read_bytes() != data:
                return None
        except OSError:
            return None
        self.kept += 1
        self.store.append(
            "note",
            {
                "truncated_output": {
                    "file": name,
                    "label": label,
                    "chars": len(text),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            },
        )
        return name


def verify_log_artifacts(record: RunRecord) -> str | None:
    """None when every cut-output log the record names is beside it and is the one it hashed; else the reason it is not."""
    for note in record.payloads("note"):
        # A note is free text or an object; only an object can name a log.
        log = note.get("truncated_output") if isinstance(note, dict) else None
        if not isinstance(log, dict):
            continue
        target = record.path.with_name(str(log.get("file", "")))
        if not target.is_file():
            return f"the output log {target.name} is missing"
        if hashlib.sha256(target.read_bytes()).hexdigest() != log.get("sha256"):
            return f"the output log {target.name} is not the one the record hashed"
    return None


def catalog_payload(versions: dict[str, str] | None) -> dict[str, Any]:
    """The catalog entry: the agent and skill versions in use, or a statement that none were available."""
    if not versions:
        return {
            "available": False,
            "versions": {},
            "note": "no agent or skill versions were available",
        }
    return {"available": True, "versions": dict(sorted(versions.items())), "note": ""}


@dataclass(frozen=True)
class ClaimResult:
    claim_id: str
    text: str
    status: str
    reasons: tuple[str, ...]


@dataclass
class RunRecord:
    entries: list[dict[str, Any]]
    chain: ChainReport
    status: str  # complete | incomplete | tampered
    missing: tuple[str, ...]
    tree_hash: str | None
    path: Path = field(default_factory=Path)

    def payloads(self, kind: str) -> list[dict[str, Any]]:
        return [e["payload"] for e in self.entries if e["kind"] == kind]

    def capture(self) -> dict[str, Any] | None:
        found = self.payloads("capture")
        return found[-1] if found else None


def read_record(path: Path, expected_head: str | None = None) -> RunRecord:
    """Read a run's record. A record that does not verify comes back with status ``tampered``, never ``complete``."""
    report, entries = verify_chain(path, expected_head)
    present = {e["kind"] for e in entries}
    missing = tuple(k for k in REQUIRED_KINDS if k not in present)
    captures = [e["payload"] for e in entries if e["kind"] == "capture"]
    last = captures[-1] if captures else None
    tree = last.get("tree_hash") if isinstance(last, dict) else None
    if not report.ok:
        status = "tampered"
    else:
        status = "incomplete" if missing else "complete"
    return RunRecord(entries, report, status, missing, tree, Path(path))


def require_tree(record: RunRecord, tree_hash: str) -> None:
    """Refuse evidence presented for a tree other than the one it was recorded against."""
    if record.status == "tampered":
        raise EvidenceTampered(record.chain.statement())
    if record.tree_hash is None:
        raise EvidenceTreeMismatch("the record has no capture, so it is bound to no tree")
    if record.tree_hash != tree_hash:
        raise EvidenceTreeMismatch(
            f"the record is bound to tree {record.tree_hash}, not {tree_hash}; it is not evidence for that tree"
        )


def capture_files(capture: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The changed files a capture lists that are shaped like ones Studio writes (an object with a text path).

    A record is read back from a file that can have been rewritten with its hashes recomputed, so a list of strings or a
    number where the list of files should be is not trusted to be one.
    """
    listed = capture.get("changed_files") if isinstance(capture, dict) else None
    if not isinstance(listed, list):
        return []
    return [f for f in listed if isinstance(f, dict) and isinstance(f.get("path"), str)]


def evaluate_claims(record: RunRecord) -> list[ClaimResult]:
    """Mark each completion claim verified, contradicted or unverified from what was observed and recorded."""
    capture = record.capture()
    observed = {f["path"]: f.get("sha256") for f in capture_files(capture)}
    tree = record.tree_hash
    checks = {c["check_id"]: c for c in record.payloads("check")}
    results: list[ClaimResult] = []
    for claim in record.payloads("claim"):
        if claim.get("tree_hash") not in (None, tree):
            continue  # made about an earlier attempt's tree; the tree it described no longer exists
        reasons: list[str] = []
        contradicted = False
        file_links, check_links = claim.get("files") or [], claim.get("checks") or []
        files_hold = bool(file_links)
        checks_hold = bool(check_links)
        if not file_links:
            reasons.append("no observed file is linked")
        if not check_links:
            reasons.append("no verification result is linked")
        for link in file_links:
            path, digest = link.get("path"), link.get("sha256")
            if capture is None or path not in observed:
                files_hold = False
                reasons.append(f"{path} is not among the files observed in the resulting tree")
            elif observed[path] != digest:
                files_hold = False
                contradicted = True
                reasons.append(f"{path} in the resulting tree is not the content the claim cites")
        for check_id in check_links:
            check = checks.get(check_id)
            if check is None:
                checks_hold = False
                reasons.append(f"check {check_id} is not recorded")
            elif check.get("tree_hash") != tree:
                checks_hold = False
                reasons.append(
                    f"check {check_id} ran against a different tree than the one captured"
                )
            elif not check.get("passed"):
                checks_hold = False
                contradicted = True
                reasons.append(f"check {check_id} did not pass")
        if contradicted:
            status = "contradicted"
        elif files_hold and checks_hold:
            status, reasons = "verified", [
                "linked files match the resulting tree and linked checks passed"
            ]
        else:
            status = "unverified"
        results.append(
            ClaimResult(
                str(claim.get("claim_id")), str(claim.get("text", "")), status, tuple(reasons)
            )
        )
    return results
