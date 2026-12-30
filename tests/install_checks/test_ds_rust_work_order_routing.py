"""The `ds work-order` lifecycle doors the launcher hands to Rust, run through both implementations.

Machine-specific, like `test_ds_rust_routing.py`: it needs the `ds-rs` binary (`DS_RS_BIN`), is
marked install_check (never collected by default) and FAILS, never skips, when the binary is absent.

    DS_RS_BIN=rust/target/debug/ds-rs py -m pytest -m install_check tests/install_checks/test_ds_rust_work_order_routing.py

For each scenario the same command lines run twice against the SAME home path, one after the other:
once through Python (`DS_FORCE_PYTHON=1`), once through `ds-rs ds`. The home is restored from a
pristine copy between the two, so the two runs see byte-identical starting points and every path a
command prints (the home, the source root, the working directory) is equal. What is compared, after
every command:

* standard output, standard error and the exit code, byte for byte (line endings included);
* every table of the authority (the canonical events the door wrote and the `business_*` rows its
  projection produced), and the spool files;
* the files left in the home, except what only Python makes (see `PYTHON_ONLY`).

Only what is genuinely different on every run is normalized, by `Normalizer` (itself tested, with
mutants that must change the comparison): a uuid is replaced by `<uuid-N>`, N the order in which
the command OUTPUTS first showed it, so the same id in two places must stay the same id; and a
timestamp that falls inside the window of this test run is replaced by `<time>`. A seeded timestamp
(the fixtures are years in the past) and every other byte are compared as they are.

The declining paths (a bound checkout, a pack type, an abbreviation, a flag Rust does not carry,
a catalog in play ...) assert that `ds-rs ds` exits 78 printing nothing and that the home, the
authority and the spool are exactly as they were, and that Python then answers them.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from core.verified_runs.run_id import RUN_ID_ENV
from interfaces.cli import ds_route
from tests.helpers import independent_runner

pytestmark = pytest.mark.install_check

REPO_ROOT = Path(__file__).resolve().parents[2]
DS_PY = REPO_ROOT / "interfaces" / "cli" / "ds.py"
NOT_ROUTED = ds_route.NOT_ROUTED

LONG = "A work order that is described at some length so that it reads like one."
#: Where the projection of a door's event is refreshed in Python only: a derived DuckDB store
#: (and the extension it installs on first use), and SQLite's own sidecar files.
PYTHON_ONLY = (
    "duckdb_extensions",
    "state/aggregate_metrics.db",
    "state/studio.db-wal",
    "state/studio.db-shm",
)


@pytest.fixture
def rs_bin() -> Path:
    named = os.environ.get("DS_RS_BIN")
    assert named and Path(named).is_file(), "ds-rs is not built: set DS_RS_BIN to the binary"
    return Path(named)


# ---------------------------------------------------------------------------------------------
# The normalizer: the only place a difference between two correct runs is allowed to disappear.
# ---------------------------------------------------------------------------------------------

UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
TIME = re.compile(
    r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)?",
)
# The duration pytest prints when a TEST-CHECK runs ("1 passed in 0.22s"), which `close` records.
DURATION = re.compile(
    r"((?<![0-9])\d+ (?:passed|failed|skipped|errors?)(?:, \d+ \w+)*) in \d+(?:\.\d+)?s"
)


class Normalizer:
    """Replace what is volatile (uuids, timestamps from this run, the seconds a pytest run took)
    and nothing else.

    `output` registers the uuids it sees, in order, so `<uuid-1>` means the same id in every
    command's output; `quiet` (for rows and spool files) replaces a registered uuid by its number
    and any other by `<uuid>`, without registering, so the order rows come back in cannot change
    a number. The first eight characters of a registered uuid (`Work order created: 1a2b3c4d`)
    are replaced by `<uuid-N>` too, where they stand alone.
    """

    def __init__(self, start: dt.datetime, end: dt.datetime):
        self.start = start - dt.timedelta(hours=1)
        self.end = end + dt.timedelta(hours=1)
        self.numbers: dict[str, int] = {}

    def _is_now(self, token: str) -> bool:
        text = token.replace("T", " ")
        offset = dt.timezone.utc
        if text.endswith("Z"):
            text = text[:-1]
        elif re.search(r"[+-]\d\d:\d\d$", text):
            text, tail = text[:-6], text[-6:]
            sign = 1 if tail[0] == "+" else -1
            offset = dt.timezone(sign * dt.timedelta(hours=int(tail[1:3]), minutes=int(tail[4:6])))
        try:
            moment = dt.datetime.fromisoformat(text).replace(tzinfo=offset)
        except ValueError:
            return False
        return self.start <= moment <= self.end

    def _apply(self, text: str, register: bool) -> str:
        if register:
            for found in UUID.findall(text):
                self.numbers.setdefault(found, len(self.numbers) + 1)

        def uuid(match: re.Match[str]) -> str:
            number = self.numbers.get(match.group(0))
            return f"<uuid-{number}>" if number else "<uuid>"

        text = UUID.sub(uuid, text)
        for found, number in self.numbers.items():
            text = re.sub(
                rf"(?<![0-9a-zA-Z-]){found[:8]}(?![0-9a-zA-Z-])", f"<uuid-{number}>", text
            )
        text = DURATION.sub(r"\1 in <secs>s", text)
        return TIME.sub(lambda m: "<time>" if self._is_now(m.group(0)) else m.group(0), text)

    def output(self, text: str) -> str:
        return self._apply(text, register=True)

    def quiet(self, text: str) -> str:
        return self._apply(text, register=False)


def _normalizer() -> Normalizer:
    now = dt.datetime.now(dt.timezone.utc)
    return Normalizer(now, now)


def test_the_normalizer_hides_a_uuid_and_a_current_timestamp_and_nothing_else():
    a, b = _normalizer(), _normalizer()
    now = dt.datetime.now(dt.timezone.utc)
    template = (
        '{"work_order_id": "%s", "created_at": "%s", "title": "Fix the thing",'
        ' "seeded": "2020-01-02T03:04:05+00:00"}\nWork order created: %s\n'
    )
    first = "0f6e0f0e-1111-4222-8333-444455556666"
    second = "9a9a9a9a-aaaa-4bbb-8ccc-dddddddddddd"
    one = a.output(template % (first, now.isoformat(), first[:8]))
    two = b.output(template % (second, (now + dt.timedelta(seconds=3)).isoformat(), second[:8]))
    assert one == two
    assert "<uuid-1>" in one and "<time>" in one and "Fix the thing" in one
    assert "2020-01-02T03:04:05+00:00" in one, "a seeded timestamp is not volatile"
    # The SQLite spelling of the same moment is normalized too.
    assert a.quiet(now.strftime("%Y-%m-%d %H:%M:%S")) == "<time>"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.replace("Fix the thing", "Fix the thin"),  # a letter
        lambda s: s.replace("2020-01-02", "2020-01-03"),  # a seeded timestamp
        lambda s: s.replace("ok", "ko"),  # a status
        lambda s: s + "\n",  # a line ending
        lambda s: s.replace("Work order created", "Work order Created"),
    ],
)
def test_a_changed_non_volatile_byte_survives_normalization(mutate):
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    uid = "0f6e0f0e-1111-4222-8333-444455556666"
    base = (
        f'{{"ok": "ok", "id": "{uid}", "at": "{now}", "title": "Fix the thing",'
        ' "seeded": "2020-01-02T03:04:05+00:00"}\nWork order created: 0f6e0f0e'
    )
    assert _normalizer().output(base) != _normalizer().output(mutate(base))


def test_only_the_seconds_a_pytest_run_took_are_hidden():
    n = _normalizer()
    assert n.quiet("1 passed in 0.22s") == n.quiet("1 passed in 12.5s") == "1 passed in <secs>s"
    assert n.quiet("2 failed, 1 passed in 3.00s") == "2 failed, 1 passed in <secs>s"
    for kept in ("1 passed in 0.22s ", "1 passed", "3 passed in 1.0s"):
        assert n.quiet(kept) != n.quiet(kept.replace("passed", "failed"))
    assert n.quiet("1 passed in 0.22s") != n.quiet("2 passed in 0.22s")
    assert n.quiet("took 5 in 3.0s") == "took 5 in 3.0s"  # not a pytest summary
    # In a JSON string the summary follows a backslash-n.
    assert n.quiet(r"[100%]\n1 passed in 0.21s\n") == r"[100%]\n1 passed in <secs>s\n"


def test_the_same_id_in_two_places_must_stay_the_same_id():
    one, two = _normalizer(), _normalizer()
    a = "0f6e0f0e-1111-4222-8333-444455556666"
    b = "9a9a9a9a-aaaa-4bbb-8ccc-dddddddddddd"
    same = one.output(f"{a} {a}")
    split = two.output(f"{a} {b}")
    assert same == "<uuid-1> <uuid-1>" and split == "<uuid-1> <uuid-2>" and same != split


def test_a_timestamp_outside_the_run_window_is_not_hidden():
    n = Normalizer(
        dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 1, 1, 1, tzinfo=dt.timezone.utc),
    )
    assert n.quiet("2026-01-01T00:30:00+00:00") == "<time>"
    assert n.quiet("2026-01-01T00:30:00Z") == "<time>"
    assert n.quiet("2026-01-01T05:30:00+00:00") == "2026-01-01T05:30:00+00:00"
    assert n.quiet("2029-12-02T00:00:00+00:00") == "2029-12-02T00:00:00+00:00"


# ---------------------------------------------------------------------------------------------
# The two implementations on one home path.
# ---------------------------------------------------------------------------------------------


class Live:
    """`root/live` holds the home, the working directory and the source root; `root/pristine`
    is the copy both runs start from."""

    def __init__(self, root: Path):
        self.root = root
        self.live = root / "live"
        self.pristine = root / "pristine"
        self.home = self.live / "home"
        self.work = self.live / "work"
        self.src = self.live / "src"

    def restore(self) -> None:
        if self.live.exists():
            _rmtree(self.live)
        shutil.copytree(self.pristine, self.live)


def _rmtree(path: Path) -> None:
    for attempt in range(5):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if attempt == 4:
                raise
            time.sleep(0.3)


def _env(live: Live, **extra: str) -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("DS_", "DREAM_STUDIO_", "CLAUDE_"))
    }
    env["HOME"] = env["USERPROFILE"] = str(live.live / "userprofile")
    env["PYTHONWARNINGS"] = "ignore"  # the unreleased-migration RuntimeWarnings are not output
    env["DREAM_STUDIO_SOURCE_ROOT"] = str(live.src)
    env.update(extra)
    return env


def seed(live: Live) -> None:
    """A migrated authority and the work orders the scenarios use, in `live`, then copied."""
    live.live.mkdir(parents=True)
    for d in (live.work / "tests", live.src, live.live / "userprofile"):
        d.mkdir(parents=True)
    (live.work / "tests" / "test_a.py").write_text("def test_ok():\n    assert True\n")
    made = subprocess.run(
        [sys.executable, str(DS_PY), "--home", str(live.home), "migrate", "init"],
        env=_env(live, DS_FORCE_PYTHON="1"),
        capture_output=True,
        cwd=live.work,
        timeout=300,
        check=False,
    )
    assert made.returncode == 0, made.stderr.decode(errors="replace")
    conn = sqlite3.connect(live.home / "state" / "studio.db")
    old = "2020-01-01T00:00:00+00:00"
    conn.execute(
        "INSERT INTO business_projects (project_id, name, description, status, created_at,"
        " updated_at, project_path) VALUES ('p1', 'Project p1', 'what', 'active', ?, ?, NULL)",
        (old, old),
    )
    for mid, order in (("m1", 1), ("m2", 2)):
        conn.execute(
            "INSERT INTO business_milestones (milestone_id, project_id, title, description, status,"
            " created_at, updated_at, order_index) VALUES (?, 'p1', ?, 'd', 'pending', ?, ?, ?)",
            (mid, f"Milestone {mid}", old, old, order),
        )

    def work_order(wid, status, kind, sequence=None, milestone="m1"):
        conn.execute(
            "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title,"
            " status, created_at, description, work_order_type, updated_at, sequence_order,"
            " last_updated_at) VALUES (?, 'p1', ?, ?, ?, ?, ?, ?, ?, ?, '2020-01-01 00:00:00')",
            (wid, milestone, f"Work order {wid}", status, old, LONG, kind, old, sequence),
        )

    def task(tid, wid, n, criteria=None, status="pending"):
        conn.execute(
            "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description,"
            " status, created_at, updated_at, acceptance_criteria) VALUES (?, ?, 'p1', ?, 'a task',"
            " ?, ?, ?, ?)",
            (tid, wid, f"Task {tid}", status, f"2020-01-01T00:00:{n:02d}+00:00", old, criteria),
        )

    work_order("w1", "created", "infrastructure", 1)
    work_order("w2", "created", "api_endpoint", 2)
    work_order("w3", "closed", "infrastructure")
    work_order("w4", "created", "infrastructure", 5)
    work_order("w5", "created", "infrastructure", 6, "m2")
    work_order("w6", "in_progress", "infrastructure", 7, "m2")
    work_order("w_ui", "created", "ui_page", 8, "m2")
    work_order("w_pack", "created", "custom_pack_type", 9, "m2")
    work_order("w_bound", "in_progress", "infrastructure", 10, "m2")
    task("t1", "w1", 1, "TEST-CHECK: tests/test_a.py::test_ok")
    task("t2", "w1", 2)
    task("t3", "w1", 3)
    task("u1", "w2", 4, "TEST-CHECK: tests/test_a.py::test_ok")
    task("x1", "w4", 5)
    task("y1", "w5", 6, "TEST-CHECK: tests/test_a.py::test_ok")
    task("z1", "w6", 7)
    task("z2", "w6", 8)
    task("ui1", "w_ui", 9)
    task("pk1", "w_pack", 10)
    task("b1", "w_bound", 11)
    conn.execute(
        "INSERT INTO business_work_order_artifacts (work_order_id, kind, instance_key, content)"
        " VALUES ('w_bound', 'report', 'checkout_binding_marker', '{}')"
    )
    conn.commit()
    conn.close()
    shutil.copytree(live.live, live.pristine)


@pytest.fixture
def live(tmp_path: Path) -> Live:
    made = Live(tmp_path)
    seed(made)
    return made


def run_python(live: Live, args: list[str], **extra: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(DS_PY), "--home", str(live.home), *args],
        env=_env(live, DS_FORCE_PYTHON="1", **extra),
        input=b"",
        capture_output=True,
        cwd=live.work,
        timeout=300,
        check=False,
    )


def run_rust(
    live: Live, rs: Path, args: list[str], *, home: bool = True, **extra: str
) -> subprocess.CompletedProcess[bytes]:
    env = _env(live, **{k: v for k, v in extra.items() if v is not None})
    env.setdefault(ds_route_code_root_env(), str(REPO_ROOT))
    env.setdefault(
        ds_route.PYTHON_ENV, sys.executable
    )  # the router hands Rust Python's interpreter
    for name in [k for k, v in extra.items() if v is None]:  # a variable to leave out
        env.pop(name, None)
    line = ["--home", str(live.home), *args] if home else list(args)
    return subprocess.run(
        [str(rs), "ds", *line],
        env=env,
        input=b"",
        capture_output=True,
        cwd=live.work,
        timeout=300,
        check=False,
    )


def ds_route_code_root_env() -> str:
    return ds_route.CODE_ROOT_ENV


# Work orders `close` can be run on: documentation work orders are exempt from the review verdict
# (so no grader is launched), and each ends in a different place.
CLOSABLE = {
    "c1": "a passing TEST-CHECK and a prose criterion: Rust declines, Python closes it for an independent runner",
    "c2": "refused: its TEST-CHECK fails",
    "c3": "refused: a task is still pending",
    "c4": "refused: never started",
    "c5": "refused: no executable criterion",
    "c6": "not a documentation work order and no review verdict stored: Rust declines",
    "c7": "closes: prose criteria and an operator attestation, no TEST-CHECK or SQL-CHECK to certify",
}


def prepare_closable(live: Live) -> None:
    """Add the work orders `close` is run on, using the Python CLI, then make that the start."""
    (live.work / "tests" / "test_b.py").write_text("def test_bad():\n    assert 1 == 2\n")
    conn = sqlite3.connect(live.home / "state" / "studio.db")
    old = "2020-01-01T00:00:00+00:00"
    conn.execute(
        "INSERT INTO business_milestones (milestone_id, project_id, title, description, status,"
        " created_at, updated_at, order_index) VALUES ('m3', 'p1', 'Milestone m3', 'd', 'pending',"
        " ?, ?, 3)",
        (old, old),
    )
    gate = "TEST-CHECK: tests/test_a.py::test_ok"
    # (id, sequence, [(task id, criteria)])
    for n, (wid, tasks) in enumerate(
        (
            ("c1", [("c1a", gate), ("c1b", "prose only: it reads well")]),
            ("c2", [("c2a", "TEST-CHECK: tests/test_b.py::test_bad")]),
            ("c3", [("c3a", gate), ("c3b", None)]),
            ("c4", [("c4a", gate)]),
            ("c5", [("c5a", "prose only: it reads well")]),
            ("c6", [("c6a", gate)]),
            ("c7", [("c7a", "prose only: it reads well")]),
        ),
        start=20,
    ):
        conn.execute(
            "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title,"
            " status, created_at, description, work_order_type, updated_at, sequence_order,"
            " last_updated_at) VALUES (?, 'p1', 'm3', ?, 'created', ?, ?, ?, ?, ?,"
            " '2020-01-01 00:00:00')",
            (
                wid,
                f"Work order {wid}",
                old,
                LONG,
                "infrastructure" if wid == "c6" else "documentation",
                old,
                n,
            ),
        )
        for k, (tid, criteria) in enumerate(tasks):
            conn.execute(
                "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description,"
                " status, created_at, updated_at, acceptance_criteria) VALUES (?, ?, 'p1', ?,"
                " 'a task', 'pending', ?, ?, ?)",
                (tid, wid, f"Task {tid}", f"2020-01-01T00:01:{n + k:02d}+00:00", old, criteria),
            )
    conn.commit()
    conn.close()
    for wid, done in (
        ("c1", ["c1a", "c1b"]),
        ("c2", ["c2a"]),
        ("c3", ["c3a"]),
        ("c5", ["c5a"]),
        ("c6", ["c6a"]),
        ("c7", ["c7a"]),
    ):
        steps = [["start", wid]]
        for t in done:
            steps += [["task-start", wid, t], ["task-done", wid, t]]
        for step in steps:
            made = run_python(live, ["work-order", *step])
            assert made.returncode == 0, (step, made.stdout, made.stderr)
    conn = sqlite3.connect(live.home / "state" / "studio.db")
    conn.execute(
        "UPDATE business_work_orders SET status = 'pushed' WHERE work_order_id IN"
        " ('c1', 'c2', 'c3', 'c5', 'c6', 'c7')"
    )
    # What `ds work-order attest` stores: a person certified the work, so it needs no check run.
    # Only a work order with no TEST-CHECK or SQL-CHECK can be closed by Rust, and the executable
    # criteria gate refuses one with none unless a person attested it.
    verdict = {
        "work_order_id": "c7",
        "passed": True,
        "certification_basis": "operator_attested",
        "attestation": "reviewed by hand",
        "summary": "Operator-attested complete: reviewed by hand",
        "scores": {},
        "gaps": [],
        "spawned_work_orders": [],
    }
    conn.execute(
        "INSERT INTO business_work_order_artifacts (work_order_id, kind, instance_key, content,"
        " created_at, updated_at) VALUES ('c7', 'review_verdict', '', ?, ?, ?)",
        (
            json.dumps(
                {
                    "__ds_envelope__": 1,
                    "generator": "ds work-order attest",
                    "created_at": old,
                    "head_commit_sha": None,
                    "content": json.dumps(verdict),
                }
            ),
            old,
            old,
        ),
    )
    conn.commit()
    conn.close()
    _rmtree(live.pristine)
    shutil.copytree(live.live, live.pristine)


@pytest.fixture(scope="module")
def closable(tmp_path_factory: pytest.TempPathFactory) -> Live:
    """Built once (about twenty Python commands) and shared: every test restores it first."""
    made = Live(tmp_path_factory.mktemp("closable"))
    seed(made)
    prepare_closable(made)
    return made


# --- What a run leaves behind ----------------------------------------------------------------


def _tables(db: Path) -> dict[str, list[list]]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        names = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                " ORDER BY name"
            )
        ]
        dump = {}
        for name in names:
            rows = [list(r) for r in conn.execute(f'SELECT * FROM "{name}"')]
            if rows:
                dump[name] = rows
        return dump
    finally:
        conn.close()


def _files(live: Live) -> dict[str, str]:
    """Relative path -> hash, for every file of the home that Rust is expected to leave too."""
    seen = {}
    for path in sorted(live.home.rglob("*")):
        rel = path.relative_to(live.home).as_posix()
        if not path.is_file() or any(rel == p or rel.startswith(p + "/") for p in PYTHON_ONLY):
            continue
        if rel.startswith(("state/studio.db", "events/")):
            continue  # compared as rows and as spool documents
        seen[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    # `close` runs from the working directory and reads the source root: neither may change.
    for name, folder in (("work", live.work), ("src", live.src)):
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                seen[f"<{name}>/{path.relative_to(folder).as_posix()}"] = hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
    return seen


def _spool(live: Live, norm: Normalizer) -> dict[str, list[str]]:
    out = {}
    for state in ("spool", "processing", "processed", "failed"):
        folder = live.home / "events" / state
        docs = []
        if folder.is_dir():
            for path in folder.rglob("*.json"):
                docs.append(norm.quiet(path.read_text(encoding="utf-8")))
        out[state] = sorted(docs)
    return out


def snapshot(live: Live, norm: Normalizer) -> dict:
    tables = {}
    for name, rows in _tables(live.home / "state" / "studio.db").items():
        cells = [[norm.quiet(c) if isinstance(c, str) else c for c in row] for row in rows]
        tables[name] = sorted(cells, key=lambda r: json.dumps(r, default=str, sort_keys=True))
    return {"tables": tables, "spool": _spool(live, norm), "files": _files(live)}


def raw_fingerprint(live: Live) -> dict:
    """Everything a declined command must leave exactly as it was: no normalization at all."""
    return {
        "tables": _tables(live.home / "state" / "studio.db"),
        "files": _files(live),
        "spool": {
            state: sorted(p.name for p in (live.home / "events" / state).rglob("*") if p.is_file())
            for state in ("spool", "processing", "processed", "failed")
        },
        "spool_bytes": {
            p.relative_to(live.home).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (live.home / "events").rglob("*")
            if p.is_file()
        },
    }


# --- Scenarios --------------------------------------------------------------------------------


def create_args(**over: str) -> list[str]:
    base = {
        "--milestone": "m1",
        "--title": "A new work order",
        "--description": LONG,
        "--module-boundary": "core/work_orders, tests",
    }
    base.update(over)
    out = ["work-order", "create", "p1"]
    for flag, value in base.items():
        out += [flag, value]
    return out


#: name -> (steps, extra environment for both implementations). `{created}` in a step is the
#: work order id the latest `create` printed.
SCENARIOS: dict[str, tuple[list[list[str]], dict[str, str]]] = {
    "start": (
        [
            ["work-order", "start", "nope"],
            ["work-order", "start", "w3"],
            ["work-order", "start", "w1"],
            ["work-order", "start", "w1"],
            ["work-order", "start", "w2"],
            ["work-order", "start", "w4", "--in-sequence"],
            ["work-order", "start", "w5", "--accept-structure", "too short"],
            [
                "work-order",
                "start",
                "w5",
                "--accept-structure=a one-task work order on purpose, see the plan",
            ],
            ["work-order", "start", "w_ui"],  # a UI type with no locked brief: a warning on stderr
        ],
        {},
    ),
    "tasks": (
        [
            ["work-order", "task-start", "w6", "z1"],
            ["work-order", "task-start", "w6", "z1"],
            ["work-order", "task-start", "w6", "z2"],
            ["work-order", "task-start", "w6", "ghost"],
            ["work-order", "task-start", "w1", "z1"],
            ["work-order", "task-start", "w_bound", "b1"],
            ["work-order", "task-done", "w6", "z1"],
            ["work-order", "task-start", "w6", "z1"],
            ["work-order", "task-done", "w6", "z1"],
            [
                "work-order",
                "task-done",
                "w6",
                "z1",
            ],
            ["work-order", "task-done", "w6", "ghost"],
            ["work-order", "task-done", "w6", "z2"],
            ["work-order", "task-done", "w1", "t1"],
        ],
        {},
    ),
    "tasks inside Claude Code": (
        [
            ["work-order", "task-start", "w6", "z1"],
            ["work-order", "task-done", "w6", "z1"],
            ["work-order", "task-done", "w6", "ghost"],
        ],
        {"CLAUDE_CODE": "1"},
    ),
    "create and add-task": (
        [
            create_args(),
            create_args(
                **{
                    "--type": "ui_page",
                    "--priority": "defect",
                    "--originating-symptom": "TEST-CHECK: tests/test_a.py::test_ok",
                }
            ),
            create_args(**{"--title": "Short description", "--description": "too short"}),
            create_args(**{"--description": ""}),
            create_args(**{"--milestone": "no-such-milestone"}),
            create_args(
                **{
                    "--module-boundary": "x" * 5,
                    "--priority": "backlog",
                    "--description": LONG + " The event retries forever and blocks the queue.",
                }
            ),
            [
                "work-order",
                "add-task",
                "{created}",
                "--title",
                "Admitted with a check",
                "--acceptance",
                "TEST-CHECK: tests/test_a.py::test_ok",
            ],
            [
                "work-order",
                "add-task",
                "{created}",
                "--title",
                "Admitted with a check",
                "--acceptance",
                "TEST-CHECK: tests/test_a.py::test_ok",
            ],
            [
                "work-order",
                "add-task",
                "{created}",
                "--title",
                "A SQL check",
                "--description",
                "what done looks like",
                "--acceptance=SQL-CHECK: SELECT 1",
            ],
            [
                "work-order",
                "add-task",
                "{created}",
                "--title",
                "A declared reason",
                "--why",
                "this cannot be computed because it is a judgement call",
            ],
            ["work-order", "add-task", "{created}", "--title", "No criterion at all"],
            [
                "work-order",
                "add-task",
                "{created}",
                "--title",
                "A missing test file",
                "--acceptance",
                "TEST-CHECK: tests/test_missing.py::test_x",
            ],
            [
                "work-order",
                "add-task",
                "{created}",
                "--title",
                "A short reason",
                "--why",
                "because",
            ],
            [
                "work-order",
                "add-task",
                "w1",
                "--title",
                "On a seeded work order",
                "--acceptance",
                "TEST-CHECK: tests/test_a.py::test_ok",
                "--project",
                "p1",
            ],
            [
                "work-order",
                "add-task",
                "nope",
                "--title",
                "On no work order",
                "--acceptance",
                "TEST-CHECK: tests/test_a.py::test_ok",
            ],
        ],
        {},
    ),
}


EXPECTED = {
    "start": ["WARNING: No locked design brief", '"delivery_boundary"', '"ok": false'],
    "tasks": ['"tasks_remaining"', '"siblings_in_progress"', '"ok": false'],
    "tasks inside Claude Code": ["todowrite_update"],
    "create and add-task": [
        "Work order created: <uuid-1>",
        "UNVERIFIED CLAIM",
        '"refusals"',
        '"remedy"',
        "Filed with no executable criterion",
    ],
}


def _created_id(stdout: str) -> str | None:
    found = re.search(r'"work_order_id": "([^"]+)"', stdout)
    return found.group(1) if found else None


def play(live: Live, runner, steps, norm: Normalizer) -> list[dict]:
    """Run `steps` one after the other against `live`; one entry per step."""
    created = ""
    results = []
    for step in steps:
        args = [created if a == "{created}" else a for a in step]
        done = runner(args)
        out = done.stdout.decode("utf-8", errors="replace")
        err = done.stderr.decode("utf-8", errors="replace")
        if step[:2] == ["work-order", "create"] and (found := _created_id(out)):
            created = found
        results.append(
            {
                "args": norm.output(" ".join(step)),
                "stdout": norm.output(out),
                "stderr": norm.output(err),
                "code": done.returncode,
                "after": snapshot(live, norm),
            }
        )
    return results


def both(live: Live, rs: Path, steps, extra: dict[str, str]) -> tuple[list[dict], list[dict]]:
    start = dt.datetime.now(dt.timezone.utc)
    live.restore()
    py_norm = Normalizer(start, start)
    py = play(live, lambda a: run_python(live, a, **extra), steps, py_norm)
    live.restore()
    rs_norm = Normalizer(start, start)
    rust = play(live, lambda a: run_rust(live, rs, a, **extra), steps, rs_norm)
    end = dt.datetime.now(dt.timezone.utc)
    assert end - start < dt.timedelta(minutes=50), "the normalizer's window would not hold"
    return py, rust


def assert_same(py: list[dict], rust: list[dict]) -> None:
    assert len(py) == len(rust)
    for n, (p, r) in enumerate(zip(py, rust)):
        for key in ("args", "stdout", "stderr", "code"):
            assert (
                r[key] == p[key]
            ), f"step {n} {p['args']}: {key}\nrust:   {r[key]!r}\npython: {p[key]!r}"
        for part in ("tables", "spool", "files"):
            assert r["after"][part] == p["after"][part], f"step {n} {p['args']}: {part}"


@pytest.mark.parametrize("name", SCENARIOS)
def test_the_lifecycle_doors_answer_as_python_does(live, rs_bin, name):
    steps, extra = SCENARIOS[name]
    py, rust = both(live, rs_bin, steps, extra)
    assert_same(py, rust)
    # The scenarios exercise both outcomes, so a door that declined everything cannot pass.
    codes = {r["code"] for r in rust}
    assert codes <= {0, 1}
    assert 0 in codes and 1 in codes, f"{name}: needs a success and a refusal, got {codes}"
    # Guards the scenarios themselves: the output shapes they are meant to reach were reached.
    seen = "\n".join(r["stdout"] + "\n" + r["stderr"] for r in rust)
    for marker in EXPECTED[name]:
        assert marker in seen, f"{name}: never printed {marker!r}"


# The closes Rust answers. A work order that registers a TEST-CHECK or SQL-CHECK (c1, c2, c3) is
# Python's: who ran the check is compared only there (see the tests below).
CLOSE_STEPS = [
    ["work-order", "close", "nope"],  # no such work order
    ["work-order", "close", "c4"],  # never started (the phase refusal comes first)
    ["work-order", "close", "c5"],  # no executable criterion
    ["work-order", "close", "c7"],  # closes; prints the criteria and the next work order
    ["work-order", "close", "c7"],  # and again: already closed
]


def test_close_answers_as_python_does(closable, rs_bin):
    py, rust = both(closable, rs_bin, CLOSE_STEPS, {})
    assert_same(py, rust)
    assert [r["code"] for r in rust] == [1, 1, 1, 0, 1]
    seen = [r["stdout"] + "\n" + r["stderr"] for r in rust]
    for step, markers in (
        (1, ['"phase_refused": true']),
        (2, ["executable_ac: no executable checks"]),
        (3, ["[criteria]", '"next_work_order"', "prose_only_criteria"]),
    ):
        for marker in markers:
            assert marker in seen[step], f"close step {step}: never printed {marker!r}"
    # The close that happened changed the authority and the spool; the refusals did not.
    closed = rust[3]["after"]["tables"]["business_work_orders"]
    assert any("c7" in row and "closed" in row for row in closed)


def _as_independent_verifier(live: Live, work_order_id: str, monkeypatch) -> dict[str, str]:
    """The two facts production uses to show a check was run by someone other than the author:
    the work order's task events name an author run, and the runner is a different run.

    The events the Python CLI wrote outside a launched run are stamped `unknown`; they are
    replaced by ones naming the author. Returns the environment that makes the process the
    verifier."""
    counter = iter(range(1, 1000))
    monkeypatch.setattr(
        independent_runner.uuid, "uuid4", lambda: uuid.UUID(int=next(counter)), raising=True
    )
    conn = sqlite3.connect(live.home / "state" / "studio.db")
    conn.execute(
        "DELETE FROM business_canonical_events WHERE work_order_id = ?"
        " AND event_type IN ('task.started', 'task.completed')",
        (work_order_id,),
    )
    conn.commit()
    conn.close()
    independent_runner.record_authors(live.home / "state" / "studio.db", work_order_id)
    return {RUN_ID_ENV: independent_runner.VERIFIER}


def test_a_close_that_registers_an_authored_check_is_declined_by_rust_and_python_answers(
    closable, rs_bin, tmp_path, monkeypatch
):
    """Rust declines (78, nothing printed or written) every work order that registers a TEST-CHECK
    or SQL-CHECK, and the launcher then gives the answer Python gives: a refusal for a runner
    nobody can name, or the close when the run is an independent one. Router and Python agree
    byte for byte, tables and spool included."""
    wrapper, log = _wrapper(tmp_path, rs_bin, mutate=False)
    start = dt.datetime.now(dt.timezone.utc)
    ids = ["c3", "c2", "c1"]
    closable.restore()
    before = raw_fingerprint(closable)
    for wid in ids:
        got = run_rust(closable, rs_bin, ["work-order", "close", wid])
        assert (got.returncode, got.stdout, got.stderr) == (NOT_ROUTED, b"", b""), wid
    assert raw_fingerprint(closable) == before, "a declined close left something behind"

    # No launched run: Python refuses, and the router prints exactly that.
    steps = [["work-order", "close", wid] for wid in ids]
    closable.restore()
    py = play(closable, lambda a: run_python(closable, a), steps, Normalizer(start, start))
    closable.restore()
    routed = play(
        closable, lambda a: run_routed(closable, wrapper, a), steps, Normalizer(start, start)
    )
    assert len(log.read_text().splitlines()) == len(steps)
    assert_same(py, routed)
    assert [r["code"] for r in routed] == [1, 1, 1]
    assert "the RUNNER is unknown" in routed[2]["stdout"]

    # An independent launched run: Rust still declines (it never closes inside one), and Python
    # closes the work order. The router and Python again print the same.
    closable.restore()
    extra = _as_independent_verifier(closable, "c1", monkeypatch)
    py = play(
        closable,
        lambda a: run_python(closable, a, **extra),
        [steps[2]],
        Normalizer(start, start),
    )
    closable.restore()
    extra = _as_independent_verifier(closable, "c1", monkeypatch)
    routed = play(
        closable,
        lambda a: run_routed(closable, wrapper, a, **extra),
        [steps[2]],
        Normalizer(start, start),
    )
    assert_same(py, routed)
    assert routed[0]["code"] == 0, routed[0]["stdout"]
    assert any(
        "c1" in row and "closed" in row
        for row in routed[0]["after"]["tables"]["business_work_orders"]
    )


CLOSE_DECLINED = {
    "--force": (["work-order", "close", "c7", "--force"], {}),
    "--skip-verify": (["work-order", "close", "c7", "--skip-verify"], {}),
    "--message": (["work-order", "close", "c7", "--message", "done"], {}),
    "--owner-answer": (["work-order", "close", "c7", "--owner-answer", "yes"], {}),
    "--accept-structure": (["work-order", "close", "c7", "--accept-structure", "why"], {}),
    "--planning-root": (["work-order", "close", "c7", "--planning-root", "p"], {}),
    "an abbreviated flag": (["work-order", "close", "c7", "--for"], {}),
    "no work order id": (["work-order", "close"], {}),
    "a second positional": (["work-order", "close", "c7", "c2"], {}),
    "a work order that needs a review verdict it does not have": (
        ["work-order", "close", "c6"],
        {},
    ),
    "no interpreter handed over by the router": (
        ["work-order", "close", "c7"],
        {ds_route.PYTHON_ENV: None},
    ),
    "no router code root": (["work-order", "close", "c7"], {ds_route.CODE_ROOT_ENV: None}),
    "a pack catalog named": (
        ["work-order", "close", "c7"],
        {"DREAM_STUDIO_CATALOG_ROOT": "/some/catalog"},
    ),
}


@pytest.mark.parametrize("name", CLOSE_DECLINED)
def test_a_close_rust_does_not_answer_is_declined_before_anything_is_written(
    closable, rs_bin, name
):
    args, extra = CLOSE_DECLINED[name]
    closable.restore()
    before = raw_fingerprint(closable)
    got = run_rust(closable, rs_bin, args, **extra)
    assert got.returncode == NOT_ROUTED, (got.returncode, got.stdout, got.stderr)
    assert got.stdout == b"" and got.stderr == b""
    assert raw_fingerprint(closable) == before, "a declined close left something behind"


# --- The comparison itself can fail -----------------------------------------------------------


def test_a_changed_answer_a_changed_row_and_a_changed_spool_file_are_caught(live, rs_bin):
    steps = [["work-order", "task-start", "w6", "z1"], ["work-order", "task-done", "w6", "z1"]]
    py, rust = both(live, rs_bin, steps, {})
    assert_same(py, rust)
    import copy

    for mutate in (
        lambda r: r[0].__setitem__("stdout", r[0]["stdout"] + "mutated\n"),
        lambda r: r[1].__setitem__("stderr", "warned\n"),
        lambda r: r[1].__setitem__("code", 1 - r[1]["code"]),
        lambda r: r[1]["after"]["tables"]["business_tasks"][0].__setitem__(0, "MUTATED"),
        lambda r: r[1]["after"]["spool"]["processed"].append("{}"),
        lambda r: r[1]["after"]["files"].update({"extra": "0"}),
    ):
        mutant = copy.deepcopy(rust)
        mutate(mutant)
        with pytest.raises(AssertionError):
            assert_same(py, mutant)


def _wrapper(tmp: Path, real: Path, *, mutate: bool) -> tuple[Path, Path]:
    """A `ds-rs` that logs each call (and the router's variable), runs the real binary and,
    when asked, adds a line to what a successful command prints."""
    log = tmp / ("mutant-calls.log" if mutate else "calls.log")
    if os.name == "nt":
        wrapper = tmp / ("wrap-mut.cmd" if mutate else "wrap.cmd")
        wrapper.write_text(
            "@echo off\r\n"
            f'echo [%{ds_route.CODE_ROOT_ENV}%] %*>> "{log}"\r\n'
            f'"{real}" %*\r\n'
            "set rc=%ERRORLEVEL%\r\n"
            + ("if %rc%==0 echo mutated\r\n" if mutate else "")
            + "exit /b %rc%\r\n"
        )
    else:
        wrapper = tmp / ("wrap-mut" if mutate else "wrap")
        wrapper.write_text(
            "#!/bin/sh\n"
            f'echo "[${ds_route.CODE_ROOT_ENV}] $@" >> "{log}"\n'
            f'"{real}" "$@"\nrc=$?\n'
            + ("[ $rc -eq 0 ] && echo mutated\n" if mutate else "")
            + "exit $rc\n"
        )
        wrapper.chmod(0o755)
    return wrapper, log


def test_a_binary_that_prints_one_more_line_fails_the_comparison(live, rs_bin, tmp_path):
    mutant, _ = _wrapper(tmp_path, rs_bin, mutate=True)
    steps = [["work-order", "task-start", "w6", "z1"]]
    py, rust = both(live, mutant, steps, {})
    with pytest.raises(AssertionError):
        assert_same(py, rust)


# ---------------------------------------------------------------------------------------------
# What Rust declines: exit 78, printing and writing nothing; Python then answers.
# ---------------------------------------------------------------------------------------------

DECLINED = {
    "a bound work order (task-done)": (["work-order", "task-done", "w_bound", "b1"], {}),
    "a pack-declared work order type (start)": (["work-order", "start", "w_pack"], {}),
    "a pack-declared type for create": (create_args(**{"--type": "custom_pack_type"}), {}),
    "a priority outside the choices": (create_args(**{"--priority": "urgent"}), {}),
    "start --checkout": (["work-order", "start", "w1", "--checkout", "somewhere"], {}),
    "start --planning-root": (["work-order", "start", "w1", "--planning-root", "p"], {}),
    "task-done --planning-root": (
        ["work-order", "task-done", "w6", "z1", "--planning-root", "p"],
        {},
    ),
    "add-task --scaffold-test": (
        ["work-order", "add-task", "w1", "--title", "T", "--scaffold-test", "tests/test_new.py"],
        {},
    ),
    "an abbreviated flag": (["work-order", "start", "w1", "--in-seq"], {}),
    "an abbreviated create flag": (
        [
            "work-order",
            "create",
            "p1",
            "--mile",
            "m1",
            "--title",
            "T",
            "--description",
            LONG,
            "--module-boundary",
            "a",
        ],
        {},
    ),
    "a missing required flag": (
        ["work-order", "create", "p1", "--milestone", "m1", "--title", "T", "--description", LONG],
        {},
    ),
    "a value that reads as a flag": (["work-order", "add-task", "w1", "--title", "-T"], {}),
    "an empty optional value": (["work-order", "add-task", "w1", "--title", "T", "--why", ""], {}),
    "a repeated flag": (["work-order", "add-task", "w1", "--title", "A", "--title", "B"], {}),
    "help": (["work-order", "start", "-h"], {}),
    "a verb Rust does not carry": (["work-order", "gates", "w1"], {}),
    "a verb that is not ported": (["work-order", "verify", "w1"], {}),
    "a pack catalog named": (
        ["work-order", "task-start", "w6", "z1"],
        {"DREAM_STUDIO_CATALOG_ROOT": "/some/catalog"},
    ),
    "no router code root": (
        ["work-order", "task-start", "w6", "z1"],
        {ds_route.CODE_ROOT_ENV: None},
    ),
}


@pytest.mark.parametrize("name", DECLINED)
def test_a_case_rust_does_not_answer_is_declined_before_anything_is_written(live, rs_bin, name):
    args, extra = DECLINED[name]
    live.restore()
    before = raw_fingerprint(live)
    got = run_rust(live, rs_bin, args, **extra)
    assert got.returncode == NOT_ROUTED, (got.returncode, got.stdout, got.stderr)
    assert got.stdout == b"" and got.stderr == b""
    assert raw_fingerprint(live) == before, "a declined command left something behind"


def test_the_options_before_the_command_must_be_exactly_home(live, rs_bin):
    live.restore()
    before = raw_fingerprint(live)
    for line, home in (
        (["--debug", "work-order", "task-start", "w6", "z1"], True),
        (["work-order", "task-start", "w6", "z1", "--home", str(live.home)], False),
        (["work-order", "task-start", "w6", "z1"], False),  # no --home: Python's default home
        (["--source-root", str(live.src), "work-order", "task-start", "w6", "z1"], True),
    ):
        got = run_rust(live, rs_bin, line, home=home)
        assert (got.returncode, got.stdout, got.stderr) == (NOT_ROUTED, b"", b""), line
    assert raw_fingerprint(live) == before


def test_a_home_with_no_authority_is_declined_and_nothing_is_created(live, rs_bin):
    live.restore()
    shutil.rmtree(live.home / "state")
    before = {p.relative_to(live.live).as_posix() for p in live.live.rglob("*")}
    got = run_rust(live, rs_bin, ["work-order", "task-start", "w6", "z1"])
    assert (got.returncode, got.stdout, got.stderr) == (NOT_ROUTED, b"", b"")
    assert {p.relative_to(live.live).as_posix() for p in live.live.rglob("*")} == before


def test_a_database_python_would_migrate_on_connect_is_declined(live, rs_bin):
    live.restore()
    conn = sqlite3.connect(live.home / "state" / "studio.db")
    conn.execute(
        "DELETE FROM _schema_version WHERE version = (SELECT MAX(version) FROM _schema_version)"
    )
    conn.commit()
    conn.close()
    before = raw_fingerprint(live)
    got = run_rust(live, rs_bin, ["work-order", "task-start", "w6", "z1"])
    assert (got.returncode, got.stdout, got.stderr) == (NOT_ROUTED, b"", b"")
    assert raw_fingerprint(live) == before


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def test_a_start_from_another_checkout_of_the_registered_repository_is_python_s(live, rs_bin):
    """Python binds the work order to the linked worktree it is run from; Rust declines (78)
    before it writes, and Python's answer is the binding."""
    repo = live.live / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "f.txt").write_text("x")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-q", "-m", "first")
    linked = live.live / "linked"
    _git(repo, "worktree", "add", "-q", str(linked), "-b", "side")
    conn = sqlite3.connect(live.home / "state" / "studio.db")
    conn.execute(
        "UPDATE business_projects SET project_path = ? WHERE project_id = 'p1'", (str(repo),)
    )
    conn.commit()
    conn.close()
    live.work = linked
    before = raw_fingerprint(live)
    declined = run_rust(live, rs_bin, ["work-order", "start", "w1"])
    assert (declined.returncode, declined.stdout, declined.stderr) == (NOT_ROUTED, b"", b"")
    assert raw_fingerprint(live) == before
    answered = run_python(live, ["work-order", "start", "w1"])
    assert answered.returncode == 0, answered.stderr.decode(errors="replace")
    assert '"checkout_bound": true' in answered.stdout.decode()


# ---------------------------------------------------------------------------------------------
# The router: ds.py itself, with the Rust binary behind a recording wrapper.
# ---------------------------------------------------------------------------------------------


def run_routed(live: Live, wrapper: Path, args: list[str], **extra: str):
    return subprocess.run(
        [sys.executable, str(DS_PY), "--home", str(live.home), *args],
        env=_env(live, DS_RS_BIN=str(wrapper), **extra),
        input=b"",
        capture_output=True,
        cwd=live.work,
        timeout=300,
        check=False,
    )


ROUTER_STEPS = [
    ["work-order", "start", "w1"],
    ["work-order", "task-start", "w1", "t1"],
    ["work-order", "task-done", "w1", "t1"],
    create_args(),
    [
        "work-order",
        "add-task",
        "{created}",
        "--title",
        "Through the router",
        "--acceptance",
        "TEST-CHECK: tests/test_a.py::test_ok",
    ],
    ["work-order", "task-done", "w1", "ghost"],
]


def test_the_launcher_runs_rust_for_each_verb_and_prints_what_python_prints(live, rs_bin, tmp_path):
    wrapper, log = _wrapper(tmp_path, rs_bin, mutate=False)
    start = dt.datetime.now(dt.timezone.utc)
    live.restore()
    py = play(live, lambda a: run_python(live, a), ROUTER_STEPS, Normalizer(start, start))
    live.restore()
    routed = play(
        live, lambda a: run_routed(live, wrapper, a), ROUTER_STEPS, Normalizer(start, start)
    )
    calls = log.read_text().splitlines()
    assert len(calls) == len(ROUTER_STEPS), calls
    # The router, not the environment, told Rust where Python's code is.
    assert all(
        line.startswith(f"[{REPO_ROOT}]") or line.startswith(f"[{REPO_ROOT.as_posix()}]")
        for line in calls
    ), calls
    assert_same(py, routed)


def test_the_launcher_hands_rust_the_interpreter_so_close_runs_in_rust(closable, rs_bin, tmp_path):
    """Each step is answered by Rust: the mutant wrapper adds a line to what Rust prints on
    success, and the close that happens shows it; the ones Python answers do not."""
    steps = [["work-order", "close", "c4"], ["work-order", "close", "c7"]]
    start = dt.datetime.now(dt.timezone.utc)
    closable.restore()
    py = play(closable, lambda a: run_python(closable, a), steps, Normalizer(start, start))
    closable.restore()
    wrapper, log = _wrapper(tmp_path, rs_bin, mutate=False)
    routed = play(
        closable, lambda a: run_routed(closable, wrapper, a), steps, Normalizer(start, start)
    )
    assert len(log.read_text().splitlines()) == len(steps)
    assert_same(py, routed)
    closable.restore()
    mutant, _ = _wrapper(tmp_path, rs_bin, mutate=True)
    got = play(closable, lambda a: run_routed(closable, mutant, a), steps, Normalizer(start, start))
    assert "mutated" not in got[0]["stdout"]  # a refusal exits 1: the wrapper adds nothing
    assert got[1]["stdout"].rstrip().endswith("mutated"), got[1]["stdout"][-200:]


def test_without_the_source_root_variable_the_checkout_is_the_source_root(live, rs_bin, tmp_path):
    """Python's default source root is the checkout `ds.py` runs from; the router hands the same
    directory to Rust."""
    wrapper, log = _wrapper(tmp_path, rs_bin, mutate=False)
    steps = [
        ["work-order", "start", "w1"],
        ["work-order", "task-start", "w1", "t1"],
        ["work-order", "task-done", "w1", "t1"],
    ]
    start = dt.datetime.now(dt.timezone.utc)

    def bare(extra):
        env = _env(live, **extra)
        env.pop("DREAM_STUDIO_SOURCE_ROOT")
        return env

    def python(args):
        return subprocess.run(
            [sys.executable, str(DS_PY), "--home", str(live.home), *args],
            env=bare({"DS_FORCE_PYTHON": "1"}),
            input=b"",
            capture_output=True,
            cwd=live.work,
            timeout=300,
            check=False,
        )

    def routed(args):
        return subprocess.run(
            [sys.executable, str(DS_PY), "--home", str(live.home), *args],
            env=bare({"DS_RS_BIN": str(wrapper)}),
            input=b"",
            capture_output=True,
            cwd=live.work,
            timeout=300,
            check=False,
        )

    live.restore()
    py = play(live, python, steps, Normalizer(start, start))
    live.restore()
    rust = play(live, routed, steps, Normalizer(start, start))
    assert len(log.read_text().splitlines()) == len(steps)
    assert json.dumps(str(REPO_ROOT))[1:-1] in py[0]["stdout"]
    assert_same(py, rust)


def test_a_declined_command_through_the_launcher_is_answered_by_python(live, rs_bin, tmp_path):
    wrapper, log = _wrapper(tmp_path, rs_bin, mutate=False)
    for args in (
        ["work-order", "start", "w_pack"],  # a pack type: Rust declines, Python refuses it
        ["work-order", "task-start", "w_bound", "b1"],  # a bound work order
        ["work-order", "start", "w1", "--in-seq"],  # an abbreviation argparse reads
    ):
        live.restore()
        asked = len(log.read_text().splitlines()) if log.exists() else 0
        expected = run_python(live, args)
        live.restore()
        routed = run_routed(live, wrapper, args)
        assert len(log.read_text().splitlines()) == asked + 1, "Rust was asked first"
        assert (routed.stdout, routed.stderr, routed.returncode) == (
            expected.stdout,
            expected.stderr,
            expected.returncode,
        ), args


def test_force_python_and_a_catalog_keep_the_work_order_commands_in_python(live, rs_bin, tmp_path):
    wrapper, log = _wrapper(tmp_path, rs_bin, mutate=False)
    live.restore()
    forced = subprocess.run(
        [
            sys.executable,
            str(DS_PY),
            "--home",
            str(live.home),
            "work-order",
            "task-start",
            "w6",
            "z1",
        ],
        env=_env(live, DS_RS_BIN=str(wrapper), DS_FORCE_PYTHON="1"),
        input=b"",
        capture_output=True,
        cwd=live.work,
        timeout=300,
        check=False,
    )
    assert forced.returncode == 0 and not log.exists()
    which = subprocess.run(
        [
            sys.executable,
            str(DS_PY),
            "--which-impl",
            "--home",
            str(live.home),
            "work-order",
            "task-start",
            "w6",
            "z1",
        ],
        env=_env(live, DS_RS_BIN=str(wrapper), DREAM_STUDIO_CATALOG_ROOT=str(tmp_path)),
        capture_output=True,
        cwd=live.work,
        timeout=300,
        check=False,
    )
    report = json.loads(which.stdout)
    assert report["implementation"] == "python" and "pack catalog" in report["reason"]


# ---------------------------------------------------------------------------------------------
# The router's own decisions, in process.
# ---------------------------------------------------------------------------------------------


def test_the_two_verb_lists_agree(rs_bin):
    listed = subprocess.run(
        [str(rs_bin), "ds", "--verb-routes"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout
    assert {tuple(r) for r in json.loads(listed)} == set(ds_route.ROUTED_WITH_ARGUMENTS)


def test_the_router_reads_the_two_words_and_home_where_argparse_does():
    arg = ds_route._argument_route
    assert arg(["work-order", "start", "w1", "--in-sequence"]) == (None, ("work-order", "start"))
    assert arg(["--home", "H", "work-order", "create", "p1"]) == ("H", ("work-order", "create"))
    assert arg(["--home=H", "work-order", "add-task", "w1"]) == ("H", ("work-order", "add-task"))
    assert arg(["work-order", "close", "w1"]) == (None, ("work-order", "close"))
    assert arg(["work-order", "list"]) is None  # a query: another route's
    assert arg(["work-order"]) is None
    assert arg(["--debug", "work-order", "start", "w1"]) is None
    assert arg(["spool", "ingest"]) is None


def test_a_pack_catalog_in_play_stops_the_router_from_routing(tmp_path, monkeypatch):
    monkeypatch.delenv("DREAM_STUDIO_CATALOG_ROOT", raising=False)
    assert ds_route.pack_catalog_reason() is None
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(tmp_path))
    assert "DREAM_STUDIO_CATALOG_ROOT" in ds_route.pack_catalog_reason()
    monkeypatch.delenv("DREAM_STUDIO_CATALOG_ROOT")
    package = tmp_path / "dream_catalog"
    package.mkdir()
    (package / "__init__.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop("dream_catalog", None)
    importlib.invalidate_caches()
    assert "dream_catalog" in ds_route.pack_catalog_reason()
    monkeypatch.setattr(ds_route, "CODE_ROOT", tmp_path)
    shutil.rmtree(package)
    (tmp_path / "packs.yaml").write_text("")
    assert "packs.yaml" in ds_route.pack_catalog_reason()
