"""Run a door scenario through the Python `ds work-order` code and print what it did.

The reference for `rust/ds-doors/tests/doors_parity.rs` (recorded into `tests/golden/` by
`rust/tools/regen-golden.sh`). One scenario is one fresh home: a database bootstrapped by the
caller, a spool root, and a work root holding any git repositories the scenario builds.

argv: scenario.json home work_root

A scenario is `{"steps": [...]}`. The steps are the same ones the Rust test runs:

  {"kind": "sql", "sql": ..., "params": [...]}       seed a row ({ROOT} in a param is the work root,
                                                     {REV:<dir>:<rev>} the commit git names there)
  {"kind": "write", "path": rel, "text": ...}        write a file under the work root
  {"kind": "git", "cwd": rel, "args": [...]}         run git with a fixed identity and dates
  {"kind": "spool", "name": n, "event": {...}}       leave an event in the spool, not yet ingested
  {"kind": "door", "name": ..., "at": iso, ...}      run a door on a pinned clock, snapshot after
  {"kind": "door", "name": "ds", "argv": [...]}      run `ds --home HOME <argv>` through the real CLI
                                                     entry (`{ROOT}` in an argument is the work root);
                                                     docs is the one text it printed; with
                                                     "expect": "decline" it is NOT run (the port must
                                                     decline it, and nothing may change); "files":
                                                     [rel, ...] adds those files' text to the step

A scenario may carry "tables_extra": [[table, order_by], ...]: snapshotted after the default tables.

The output is `{"steps": [{"docs": [...], "stderr": [...], "code": n, "snapshot": {...}}]}` with
the work root replaced by `<ROOT>` everywhere it appears.

Time and ids are pinned so the output is a function of the scenario: `datetime.datetime` is
replaced before the repository is imported, and `uuid.uuid4` hands out a counter to the modules
that build a door's ids (and the real thing to everyone else).
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import io
import json
import os
import re
import subprocess
import sys
import types
import uuid as _uuid
from pathlib import Path

scenario_file, home_arg, root_arg = sys.argv[1], sys.argv[2], sys.argv[3]
HOME = Path(home_arg)
ROOT = Path(root_arg)

os.environ["DREAM_STUDIO_HOME"] = str(HOME)
os.environ["DS_SPOOL_ROOT"] = str(HOME / "events")
os.environ["DREAM_STUDIO_DB_PATH"] = str(HOME / "state" / "studio.db")
os.environ["DREAM_STUDIO_CREATE_AUTHORITY"] = str(HOME / "state" / "studio.db")
os.environ["LC_ALL"] = "C"
os.environ.pop("CLAUDE_CODE", None)
os.environ["GIT_TERMINAL_PROMPT"] = "0"

if os.environ.get("DS_REF_DEBUG"):
    import logging

    logging.basicConfig(level=logging.DEBUG, stream=sys.stderr)

CLOCK = ["2030-01-01T00:00:00+00:00"]


class FakeDT(_dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return _dt.datetime.fromisoformat(CLOCK[0])


_dt.datetime = FakeDT

_COUNTER = [1]
_REAL_UUID4 = _uuid.uuid4
_PINNED_MODULES = {
    "canonical.events.envelope",
    "core.work_orders.mutations",
    "core.work_orders.start_main",
    "core.clients.mutations",
    "core.profiles.mutations",
    "core.projects.mutations_register",
    "core.milestones.mutations",
    "core.design_briefs.mutations",
}


def _uuid4():
    caller = sys._getframe(1).f_globals.get("__name__", "")
    if caller in _PINNED_MODULES or caller.startswith("dataclasses"):
        n = _COUNTER[0]
        _COUNTER[0] += 1
        return _uuid.UUID(int=n)
    return _REAL_UUID4()


_uuid.uuid4 = _uuid4

sys.path.insert(
    0, str(Path(__file__).resolve().parents[3]) if "__file__" in globals() else os.getcwd()
)

DB = HOME / "state" / "studio.db"

# THE REFERENCE RUNS WITHOUT THE DUCKDB ANALYTICS STORE, and the doors' projection tick
# (`sync_tick`, which builds `ProjectionRunner(analytics=False)`) no longer opens one. It used to:
# every tick opened the store and derived `events_fact` from the authority through DuckDB's own
# copy of SQLite. That is not part of what a door answers or writes into the tables compared here
# (the tick is fail-open without it), and it did two harmful things in this process: it
# downloaded a 23 MB extension per scenario, and, when a query ran past two seconds, DuckDB
# printed its progress bar to the standard-output handle it had cached. This script used to
# `dup2` stderr over fd 1 to keep that bar out of the JSON;
# on Windows the dup closed the original handle, DuckDB kept writing to its number, and the
# next file the process opened was given the same number -- studio.db or its -wal. The bar's
# bytes were written into the database, which read back as "database disk image is malformed",
# "file is not a database", or silently without the transactions the overwritten WAL held.
# With no DuckDB connection there is nothing in the process that writes to a handle we did not
# open, so fd 1 is left alone: noise on stdout is a JSON parse error, never a damaged database.
SOURCE_ROOT = ROOT / "src"


def _norm_text(text: str) -> str:
    # Text that went through JSON more than once doubles every backslash each time.
    variants = {str(ROOT), str(ROOT).replace("\\", "/")}
    variants |= {str(ROOT).replace("\\", "\\" * (1 << n)) for n in range(1, 5)}
    for v in sorted(variants, key=len, reverse=True):
        text = text.replace(v, "<ROOT>")
    # The separator after the root is the platform's; a recorded fixture must not be.
    for n in (16, 8, 4, 2, 1):
        text = text.replace("<ROOT>" + "\\" * n, "<ROOT>/")
    return text


def _path_char(c: str) -> bool:
    return (c.isascii() and c.isalnum()) or c in "_.-/"


def _slashes_after_root(text: str) -> str:
    """The separators INSIDE a path under the root, as `/`: Python joins with the platform's, so
    `<ROOT>/box` + `r1` is `<ROOT>/box\\r1` on Windows and `<ROOT>/box/r1` elsewhere. Only a single
    backslash between two path characters is one (`\\"` and the doubled backslashes of text that
    went through JSON are not). Twin of `norm_text` in `tests/common/mod.rs`: change one, change both.
    """
    out = []
    i = 0
    while True:
        j = text.find("<ROOT>", i)
        if j < 0:
            out.append(text[i:])
            return "".join(out)
        k = j + len("<ROOT>")
        out.append(text[i:k])
        while k < len(text):
            c = text[k]
            if _path_char(c):
                out.append(c)
            elif (
                c == "\\"
                and k > j + 6
                and _path_char(text[k - 1])
                and k + 1 < len(text)
                and _path_char(text[k + 1])
            ):
                out.append("/")
            else:
                break
            k += 1
        i = k


def _map_strings(value, fn):
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, list):
        return [_map_strings(v, fn) for v in value]
    if isinstance(value, dict):
        return {k: _map_strings(v, fn) for k, v in value.items()}
    return value


def _cell(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return f"int:{int(v)}"
    if isinstance(v, int):
        return f"int:{v}"
    if isinstance(v, float):
        return f"real:{v}"
    if isinstance(v, bytes):
        return "blob"
    return "text:" + _slashes_after_root(_norm_text(v))


TABLES = {
    "business_work_orders": "work_order_id",
    "business_tasks": "task_id",
    "business_work_order_artifacts": "work_order_id, kind, instance_key",
    "business_canonical_events": "event_id",
    "business_milestones": "milestone_id",
    "work_order_dependencies": "work_order_id, depends_on_id",
    "ds_config": "key",
}
VOLATILE = {("business_canonical_events", "received_at")}


def _dump(conn, table, order):
    cur = conn.execute(f"SELECT * FROM {table} ORDER BY {order}")
    names = [d[0] for d in cur.description]
    rows = []
    for row in cur.fetchall():
        rows.append(
            [
                f"{n}=" + ("<volatile>" if (table, n) in VOLATILE else _cell(v))
                for n, v in zip(names, row)
            ]
        )
    return rows


def _spool():
    out = {}
    base = HOME / "events"
    for state in ("spool", "processing", "processed", "failed"):
        d = base / state
        files = {}
        if d.is_dir():
            for f in sorted(d.iterdir()):
                if f.is_file() and f.suffix == ".json":
                    files[f.name] = json.loads(_norm_text(f.read_text(encoding="utf-8")))
        out[state] = files
    return out


def snapshot():
    import sqlite3

    conn = sqlite3.connect(DB)
    try:
        # A table a scenario dropped is simply absent from the snapshot.
        present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        tables = {t: _dump(conn, t, o) for t, o in TABLES.items() if t in present}
    finally:
        conn.close()
    return {"tables": tables, "spool": _spool()}


_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_AUTHOR_DATE": "2030-01-01T00:00:00+0000",
    "GIT_COMMITTER_DATE": "2030-01-01T00:00:00+0000",
}


def _git(step):
    (ROOT / step.get("cwd", ".")).mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *step["args"]],
        cwd=ROOT / step.get("cwd", "."),
        env={**os.environ, **_GIT_ENV},
        check=True,
        capture_output=True,
    )


def _rev(match):
    out = subprocess.run(
        ["git", "rev-parse", match.group(2)],
        cwd=ROOT / match.group(1),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return out.stdout.strip()


def _param(p):
    if not isinstance(p, str):
        return p
    return re.sub(r"\{REV:([^:}]*):([^}]*)\}", _rev, p.replace("{ROOT}", str(ROOT)))


def _install_gh(script, calls):
    """Answer the `gh` and `git` questions main_ci asks from a script, call by call.

    Only `core.health.main_ci` is given the stand-in, so every other subprocess is real. An
    exhausted script reads as `gh` not being installed.
    """
    from core.health import main_ci

    queue = list(script)

    def fake(argv, **kw):
        cwd = kw.get("cwd")
        calls.append(
            {
                "argv": list(argv),
                "cwd": None if cwd is None else str(cwd),
                "timeout": kw.get("timeout"),
            }
        )
        if not queue:
            raise FileNotFoundError(2, "No such file or directory")
        step = queue.pop(0)
        raise_kind = step.get("raise")
        if raise_kind == "FileNotFoundError":
            raise FileNotFoundError(2, "No such file or directory")
        if raise_kind == "TimeoutExpired":
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
        if raise_kind == "OSError":
            raise OSError(step["msg"])
        return types.SimpleNamespace(
            returncode=step.get("code", 0),
            stdout=step.get("stdout", ""),
            stderr=step.get("stderr", ""),
        )

    main_ci.subprocess = types.SimpleNamespace(run=fake, TimeoutExpired=subprocess.TimeoutExpired)


def _no_inline_verify():
    """The port never runs the review, so neither does the reference: a re-verify raises."""

    def refuse(*args, **kwargs):
        raise RuntimeError("re-verifying spawns LLM graders, which this port does not do")

    import core.work_orders.verify as verify
    import core.work_orders.verify_main as verify_main

    verify.verify_work_order = refuse
    verify_main.verify_work_order = refuse


def _docs(text: str):
    dec = json.JSONDecoder()
    docs, i = [], 0
    while i < len(text):
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            break
        if text[i] == "{":
            doc, i = dec.raw_decode(text, i)
            docs.append(doc)
        else:
            # A line of text a command prints between its documents, as a string.
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            docs.append(text[i:end].rstrip())
            i = end
    return docs


def _run_door(step):
    name = step["name"]
    out, err = io.StringIO(), io.StringIO()
    gh_calls = None
    code = 0
    cwd = ROOT / step.get("cwd", "src")
    saved = os.getcwd()
    os.chdir(cwd)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if name == "task-start":
                from core.work_orders.mutations import start_task

                r = start_task(
                    work_order_id=step["wo"],
                    task_id=step["task"],
                    source_root=SOURCE_ROOT,
                    dream_studio_home=HOME,
                )
                print(json.dumps(r, indent=2))
                code = 0 if r.get("ok") else 1
            elif name == "task-done":
                from interfaces.cli.commands.work_order_tasks import _work_order_task_done

                code = _work_order_task_done(
                    work_order_id=step["wo"],
                    task_id=step["task"],
                    source_root=SOURCE_ROOT,
                    dream_studio_home=HOME,
                )
            elif name == "start":
                from interfaces.cli.commands.work_order_lifecycle import _work_order_start

                code = _work_order_start(
                    work_order_id=step["wo"],
                    source_root=SOURCE_ROOT,
                    dream_studio_home=HOME,
                    in_sequence=bool(step.get("in_sequence")),
                    accept_structure=step.get("accept_structure"),
                )
            elif name == "create":
                from interfaces.cli.commands.work_order_query import _work_order_create

                code = _work_order_create(
                    project_id=step["project"],
                    milestone_id=step.get("milestone"),
                    title=step["title"],
                    description=step.get("description", ""),
                    work_order_type=step.get("type"),
                    priority=step.get("priority", "normal"),
                    originating_symptom=step.get("symptom"),
                    module_boundary=step.get("boundary"),
                    source_root=SOURCE_ROOT,
                    dream_studio_home=HOME,
                )
            elif name == "add-task":
                from interfaces.cli.commands.work_order_query import _work_order_add_task

                code = _work_order_add_task(
                    work_order_id=step["wo"],
                    title=step["title"],
                    description=step.get("description", ""),
                    acceptance_criteria=step.get("acceptance"),
                    project_id=step.get("project"),
                    source_root=SOURCE_ROOT,
                    dream_studio_home=HOME,
                    why=step.get("why"),
                    scaffold_test=None,
                )
            elif name == "ds":
                from interfaces.cli.ds import main as ds_main

                argv = [_param(a) for a in step["argv"]]
                code = ds_main(["--home", str(HOME), *argv])
            elif name in ("block", "unblock", "delete"):
                from interfaces.cli.commands import work_order_lifecycle as lifecycle

                kwargs = dict(
                    work_order_id=step["wo"], source_root=SOURCE_ROOT, dream_studio_home=HOME
                )
                if name == "unblock":
                    code = lifecycle._work_order_unblock(**kwargs)
                else:
                    kwargs["reason"] = step.get("reason", "")
                    code = getattr(lifecycle, f"_work_order_{name}")(**kwargs)
            elif name == "affirm-impact":
                from interfaces.cli.commands.work_order_query import _work_order_affirm_impact

                code = _work_order_affirm_impact(
                    work_order_id=step["wo"],
                    touched=step.get("touched", []),
                    note=step.get("note", ""),
                    source_root=SOURCE_ROOT,
                    dream_studio_home=HOME,
                )
            elif name == "amend-boundary":
                from interfaces.cli.commands.work_order_query import _work_order_amend_boundary

                code = _work_order_amend_boundary(
                    work_order_id=step["wo"],
                    module_boundary=step["boundary"],
                    reason=step["reason"],
                    source_root=SOURCE_ROOT,
                    dream_studio_home=HOME,
                )
            elif name == "carry-over":
                from interfaces.cli.commands.work_order_query import _work_order_carry_over

                code = _work_order_carry_over(
                    work_order_id=step["wo"],
                    task_ids=step["tasks"],
                    title=step["title"],
                    reason=step["reason"],
                    source_root=SOURCE_ROOT,
                    dream_studio_home=HOME,
                )
            elif name in ("review", "pushed", "ci-failed"):
                # The dispatch of `ds work-order review|pushed|ci-failed`, inline in Python.
                from core.work_orders.mutations import advance_work_order

                advanced = advance_work_order(
                    work_order_id=step["wo"],
                    to={"review": "in_review", "pushed": "pushed", "ci-failed": "ci_issues"}[name],
                    note=step.get("note"),
                    source_root=SOURCE_ROOT,
                    dream_studio_home=HOME,
                )
                print(json.dumps(advanced, indent=2))
                code = 0 if advanced.get("ok") else 1
            elif name in ("set-order", "add-dep", "remove-dep"):
                from interfaces.cli.commands import work_order_tasks as ordering

                if name == "set-order":
                    code = ordering._work_order_set_order(
                        work_order_id=step["wo"],
                        sequence_order=step["order"],
                        source_root=SOURCE_ROOT,
                        dream_studio_home=HOME,
                    )
                else:
                    code = getattr(ordering, "_work_order_" + name.replace("-", "_"))(
                        work_order_id=step["wo"],
                        depends_on_id=step["dep"],
                        source_root=SOURCE_ROOT,
                        dream_studio_home=HOME,
                    )
            elif name == "close":
                from interfaces.cli.commands.work_order_lifecycle import _work_order_close

                gh_calls = []
                _install_gh(step.get("gh", []), gh_calls)
                _no_inline_verify()
                # Who ran an authored check is compared only by the Python close. The Rust
                # close declines every work order that registers a TEST-CHECK or SQL-CHECK
                # unless it is told to certify (the parity tests tell it to), so this parity
                # covers the gates themselves and the independence rule is not in it.
                from core.work_orders import close_gates as _cg

                _cg.refusals_for = lambda *a, **k: []
                code = _work_order_close(
                    work_order_id=step["wo"],
                    source_root=SOURCE_ROOT,
                    dream_studio_home=HOME,
                )
            else:
                raise SystemExit(f"unknown door {name}")
    except BaseException as exc:  # a traceback is Python's refusal
        code = 1
        err.write(f"RAISED {type(exc).__name__}\n")
    finally:
        os.chdir(saved)
    docs = _docs(_norm_text(out.getvalue()))
    if name == "ds":
        # What a `ds` command printed, as the text it printed (not parsed): its documents are
        # JSON, but some lines are prose, and the byte-for-byte text is the contract.
        docs = [_norm_text(out.getvalue())]
        if step.get("files"):
            docs.append(
                {
                    rel: (
                        _norm_text((ROOT / rel).read_bytes().decode("utf-8").replace("\r\n", "\n"))
                        if (ROOT / rel).is_file()
                        else None
                    )
                    for rel in step["files"]
                }
            )
    if gh_calls is not None:
        # What main_ci was asked, last: the commands and the directory they ran in.
        docs.append(json.loads(_norm_text(json.dumps({"gh_calls": gh_calls}))))
    # Applied to the decoded strings, never to the JSON text they were printed as, where a path
    # separator is a doubled backslash and an escaped newline after a path would be taken for one.
    return {
        "docs": _map_strings(docs, _slashes_after_root),
        "stderr": [_slashes_after_root(_norm_text(line)) for line in err.getvalue().splitlines()],
        "code": code,
    }


def main():
    import sqlite3

    # DO NOT `os.dup2` OVER FD 1 HERE. On Windows that closes the process's original standard
    # output handle while native code (DuckDB, before it was switched off above) may still hold
    # its number, and the number is then reused by whatever file is opened next. See the note
    # above. Python-level prints are already captured by `_run_door`.
    real_stdout = sys.stdout

    scenario = json.load(open(scenario_file, encoding="utf-8"))
    for table, order in scenario.get("tables_extra", []):
        TABLES[table] = order
    results = []
    for step in scenario["steps"]:
        kind = step["kind"]
        if kind == "sql":
            conn = sqlite3.connect(DB)
            conn.execute("PRAGMA foreign_keys = ON")
            params = [_param(p) for p in step.get("params", [])]
            conn.execute(step["sql"], params)
            conn.commit()
            conn.close()
        elif kind == "write":
            path = ROOT / step["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(step["text"].encode("utf-8"))
        elif kind == "git":
            _git(step)
        elif kind == "spool":
            spool = HOME / "events" / "spool"
            spool.mkdir(parents=True, exist_ok=True)
            (spool / f"{step['name']}.json").write_text(json.dumps(step["event"]), encoding="utf-8")
        elif kind == "door":
            CLOCK[0] = step["at"]
            if step.get("expect") == "decline":
                # Not run: the port must decline this line, and decline means Python answers it,
                # which the routing test (tests/install_checks/test_ds_rust_routing.py) runs.
                res = {"docs": [], "stderr": [], "code": 0}
            else:
                res = _run_door(step)
            res["snapshot"] = snapshot()
            if os.environ.get("DS_REF_DEBUG"):
                conn = sqlite3.connect(DB)
                res["debug"] = {
                    t: [list(r) for r in conn.execute(f"SELECT * FROM {t}")]
                    for t in (
                        "projection_state",
                        "projection_dead_letter",
                        "projection_retry_queue",
                    )
                }
                conn.close()
            results.append(res)
        else:
            raise SystemExit(f"unknown step {kind}")
    # TRIPWIRE for the note above: if anything opened the analytics store anyway, say so loudly.
    for leftover in ("aggregate_metrics.db", "duckdb_extensions"):
        for base in (HOME / "state", HOME):
            if (base / leftover).exists():
                raise SystemExit(
                    f"the reference opened the DuckDB analytics store ({base / leftover})"
                )
    real_stdout.write(json.dumps({"steps": results}))
    real_stdout.flush()


main()
