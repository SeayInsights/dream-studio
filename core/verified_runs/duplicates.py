"""The duplicate registry and the duplicate check (work order f4b0cb94).

The registry is a SQLite file this harness owns. It is not studio.db and no Dream Studio migration touches it. It holds
one row per function of the target repository at one recorded commit: location, the normalized-AST fingerprint
and the structure grams used for near matches. Python is read by ``pyfunctions``; JavaScript, TypeScript and Rust are
read by ``ds-rs ast`` (``native``) when that binary is installed, and are otherwise not indexed, as before. A function
is only ever compared with functions of its own language family: the fingerprints of two languages never meet.
``refresh`` replaces its rows from a commit, so what it says always names the commit it was built from.

WHAT IS FLAGGED. A function the run added, or changed beyond its docstring, is looked up:
  exact - an existing function with the same normalized fingerprint (strength 1.0);
  near  - an existing function whose structure similarity is at least ``NEAR_THRESHOLD``, with a reason saying it is a
          similarity and not a match.
Functions under ``MIN_NODES`` syntax nodes are not searched; short getters would match everything.

WHAT RESOLVES A FLAG.
  reuse         - the run no longer adds the function (or it shrank below the size floor); there is nothing to record,
                  because the check is re-run on the final tree.
  justification - for a near candidate only: a stated reason, per candidate, that the new function is not a reuse.
                  A placeholder is not a reason. An exact duplicate cannot be justified away.
  override      - the owner approved this function, in this run, at this fingerprint (``approvals.OwnerApprovals``).
                  The provider and the run environment cannot make one.

``NEAR_THRESHOLD`` and ``MIN_NODES`` come from ``docs/verified-runs/duplicate-threshold-measurement.md``, which records
what the flags looked like on real functions before the numbers were fixed.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator

from core.verified_runs import native
from core.verified_runs.approvals import OwnerApproval, OwnerApprovals
from core.verified_runs.isolation import _git_env
from core.verified_runs.pyfunctions import (
    UNREADABLE_SOURCE,
    ChangeSet,
    FunctionInfo,
    decode_source,
    extract_functions,
)

MIN_NODES = 40
NEAR_THRESHOLD = 0.80
MIN_JUSTIFICATION_CHARS = 20
MIN_REASON_WORDS = 4  # distinct words that are not placeholders
# Third-party and build trees whose JavaScript, TypeScript and Rust the registry does not index.
_VENDORED = ("node_modules", "vendor", "dist", "target")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS functions (
    path TEXT NOT NULL, qualname TEXT NOT NULL, lineno INTEGER NOT NULL, end_lineno INTEGER NOT NULL,
    fingerprint TEXT NOT NULL, nodes INTEGER NOT NULL, grams TEXT NOT NULL, commit_sha TEXT NOT NULL,
    PRIMARY KEY (path, qualname)
);
CREATE INDEX IF NOT EXISTS functions_fingerprint ON functions (fingerprint);
CREATE INDEX IF NOT EXISTS functions_nodes ON functions (nodes);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def language_family(path: str) -> str:
    """The family a file's functions are compared within: Python, JavaScript/TypeScript, or Rust."""
    if path.endswith(".py"):
        return "python"
    if path.endswith(".rs"):
        return "rust"
    return "js" if native.handles(path) else ""


def _vendored(rel: str) -> bool:
    return any(part in _VENDORED for part in rel.split("/")[:-1])


@dataclass(frozen=True)
class Candidate:
    path: str
    qualname: str
    lineno: int
    end_lineno: int
    commit: str
    strength: float
    kind: str  # exact | near
    reason: str

    @property
    def key(self) -> str:
        return f"{self.path}::{self.qualname}"


@dataclass(frozen=True)
class RefreshReport:
    commit: str
    files: int
    functions: int


class Registry:
    def __init__(self, db_path: Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """A connection that commits (or rolls back) and is then closed; ``with sqlite3.connect()`` alone never closes."""
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def indexed_commit(self) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'commit'").fetchone()
        return row["value"] if row else None

    def refresh(
        self, repo: Path, commit: str, exclude_prefixes: Iterable[str] = ("tests/",)
    ) -> RefreshReport:
        """Replace the registry's rows with the functions of ``repo`` at ``commit`` (a full sha is recorded)."""
        sha = _git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()
        # -z: git quotes a name with a non-ASCII character unless told not to, and a quoted name never ends in ".py".
        names = _git(repo, "ls-tree", "-r", "-z", "--name-only", sha).split("\0")
        skip = tuple(exclude_prefixes)
        rows = []
        files = 0
        read_native = native.available()
        for rel in names:
            if rel.startswith(skip):
                continue
            if rel.endswith(".py"):
                source = decode_source(_git_bytes(repo, "show", f"{sha}:{rel}"))
                try:
                    found = list(extract_functions(source, rel).values())
                except UNREADABLE_SOURCE:
                    continue
            elif read_native and native.handles(rel) and not _vendored(rel):
                text = _git_bytes(repo, "show", f"{sha}:{rel}").decode("utf-8", errors="replace")
                found = native.functions_of_source(rel, text)
                if found is None:
                    continue
            else:
                continue
            files += 1
            for info in found:
                rows.append(
                    (
                        info.path,
                        info.qualname,
                        info.lineno,
                        info.end_lineno,
                        info.fingerprint,
                        info.nodes,
                        json.dumps(info.grams),
                        sha,
                    )
                )
        with self._connect() as conn:
            conn.execute("DELETE FROM functions")
            conn.executemany("INSERT INTO functions VALUES (?,?,?,?,?,?,?,?)", rows)
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('commit', ?)", (sha,))
        return RefreshReport(sha, files, len(rows))

    def candidates(
        self,
        info: FunctionInfo,
        exclude: Iterable[tuple[str, str]] = (),
        min_nodes: int = MIN_NODES,
        threshold: float = NEAR_THRESHOLD,
    ) -> list[Candidate]:
        """Existing functions that look like ``info``, strongest first. ``exclude`` holds (path, qualname) pairs that
        are not candidates: the function itself and anything the run removed or renamed away."""
        if info.nodes < min_nodes:
            return []
        skip = set(exclude) | {info.key}
        family = language_family(info.path)
        low, high = int(info.nodes * 0.6), int(info.nodes * 1.6) + 5
        out: list[Candidate] = []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM functions WHERE nodes BETWEEN ? AND ?", (low, high)
            ).fetchall()
        mine = info.gram_counter()
        for row in rows:
            if (row["path"], row["qualname"]) in skip or language_family(row["path"]) != family:
                continue
            if row["fingerprint"] == info.fingerprint:
                strength, kind = 1.0, "exact"
                reason = "identical after normalization: renamed locals, docstring, comments and layout do not matter"
            else:
                theirs = Counter({k: v for k, v in json.loads(row["grams"])})
                keys = mine.keys() | theirs.keys()
                union = sum(max(mine[k], theirs[k]) for k in keys)
                strength = sum(min(mine[k], theirs[k]) for k in keys) / union if union else 0.0
                if strength < threshold:
                    continue
                kind = "near"
                reason = (
                    f"same structure at {strength:.2f} (shared runs of syntax node types); this is a similarity, "
                    "not a match: it differs in constants or names"
                    if strength >= 0.999
                    else f"similar structure at {strength:.2f} (shared runs of syntax node types); "
                    "this is a similarity, not a match"
                )
            out.append(
                Candidate(
                    row["path"],
                    row["qualname"],
                    row["lineno"],
                    row["end_lineno"],
                    row["commit_sha"],
                    round(strength, 4),
                    kind,
                    reason,
                )
            )
        return sorted(out, key=lambda c: (-c.strength, c.path, c.qualname))


def _git(repo: Path, *args: str) -> str:
    return _git_bytes(repo, *args).decode("utf-8", errors="replace")


def _git_bytes(repo: Path, *args: str) -> bytes:
    done = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, env=_git_env())
    if done.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed: {done.stderr.decode('utf-8', errors='replace').strip()}"
        )
    return done.stdout


# ---- the check -------------------------------------------------------------------------------------------------


@dataclass
class Flag:
    function: FunctionInfo
    candidates: list[Candidate]
    status: str = "open"  # open | justified | overridden
    detail: str = ""

    @property
    def key(self) -> str:
        return f"{self.function.path}::{self.function.qualname}"


@dataclass
class DuplicateReport:
    status: str  # UNVERIFIED | CLEAR | FLAGGED | RESOLVED
    indexed_commit: str | None
    flags: list[Flag] = field(default_factory=list)
    overrides: list[str] = field(
        default_factory=list
    )  # function keys passed on the owner's approval
    rejected: list[str] = field(
        default_factory=list
    )  # justifications and approvals that were refused, with why
    detail: str = ""

    @property
    def satisfied(self) -> bool:
        return self.status in ("CLEAR", "RESOLVED")


def override_subject(run_id: str, info: FunctionInfo) -> dict[str, str]:
    """What the owner approves: this function, at this exact normalized content, in this run."""
    return {
        "kind": "duplicate_override",
        "run_id": run_id,
        "function": f"{info.path}::{info.qualname}",
        "fingerprint": info.fingerprint,
    }


_PLACEHOLDERS = frozenset(
    "tbd todo fixme xxx na none null nil test asdf lorem ipsum foo bar baz".split()
)
_WORD = re.compile(r"[^\W\d_]{2,}")


def _valid_reason(text: object) -> bool:
    """A reason is long enough and says something: a run of one letter, or of "TBD", is a placeholder, not a reason."""
    if not isinstance(text, str) or len(text.strip()) < MIN_JUSTIFICATION_CHARS:
        return False
    words = {w.lower() for w in _WORD.findall(text)} - _PLACEHOLDERS
    return len(words) >= MIN_REASON_WORDS


def check_duplicates(
    registry: Registry,
    changes: ChangeSet,
    run_id: str,
    justifications: dict[str, dict[str, str]] | None = None,
    overrides: dict[str, OwnerApproval] | None = None,
    approvals: OwnerApprovals | None = None,
    expected_commit: str | None = None,
) -> DuplicateReport:
    """Look up each added or behavior-changed function and decide whether every flag is resolved.

    ``justifications`` maps a function key to {candidate key: reason}. ``overrides`` maps a function key to the owner's
    approval of it; ``approvals`` is what checks them. ``expected_commit`` is the commit the registry must have been
    built from (the run's base): the registry file is shared by every run, so another run that rebuilt it from a
    different repository or commit would otherwise be searched as if it were this one.
    """
    indexed = registry.indexed_commit()
    if indexed is None:
        return DuplicateReport(
            "UNVERIFIED",
            None,
            detail="the duplicate registry has not been built from any commit, so nothing was searched",
        )
    if expected_commit is not None and indexed != expected_commit:
        return DuplicateReport(
            "UNVERIFIED",
            indexed,
            detail=(
                f"the duplicate registry holds commit {indexed[:12]}, not this run's base {expected_commit[:12]} "
                "(another run rebuilt the shared registry), so nothing was searched"
            ),
        )
    gone = {r.key for r in changes.removed} | {r.before.key for r in changes.renamed}
    gone |= {r.key for r in changes.native.removed} | {r.before.key for r in changes.native.renamed}
    subjects = [
        *changes.added,
        *[c.after for c in changes.changed if not c.docs_only],
        *changes.native.added,
        *[c.after for c in changes.native.changed if not c.docs_only],
    ]
    flags = [
        Flag(info, found) for info in subjects if (found := registry.candidates(info, exclude=gone))
    ]
    report = DuplicateReport("CLEAR", indexed)
    for flag in flags:
        approval = (overrides or {}).get(flag.key)
        if approval is not None:
            if approvals is not None and approvals.verify(
                approval, override_subject(run_id, flag.function)
            ):
                flag.status, flag.detail = "overridden", "approved by the owner"
                report.overrides.append(flag.key)
            else:
                report.rejected.append(
                    f"{flag.key}: the override is not an owner approval of this function in this run"
                )
        if flag.status == "open":
            exact = [c for c in flag.candidates if c.kind == "exact"]
            given = (justifications or {}).get(flag.key, {})
            if exact:
                where = ", ".join(c.key for c in exact[:3])
                flag.detail = f"exact duplicate of {where}: reuse it or obtain the owner's approval"
                if given:
                    report.rejected.append(
                        f"{flag.key}: an exact duplicate cannot be justified away"
                    )
            else:
                missing = [c.key for c in flag.candidates if not _valid_reason(given.get(c.key))]
                for key in missing:
                    if key in given:
                        report.rejected.append(
                            f"{flag.key}: the reason given for {key} is not a reason"
                        )
                if missing:
                    flag.detail = "no stated reason for: " + ", ".join(missing)
                else:
                    flag.status, flag.detail = (
                        "justified",
                        "a reason is recorded for every candidate",
                    )
    report.flags = flags
    if any(f.status == "open" for f in flags):
        report.status = "FLAGGED"
    elif flags:
        report.status = "RESOLVED"
    return report
