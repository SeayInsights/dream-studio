"""Run `ds usage record` and `ds gate record` through the Python code and print what they did.

The reference for `rust/ds-doors/tests/telemetry_parity.rs` (recorded into `tests/golden/` by
`rust/tools/regen-golden.sh`). One scenario is one fresh home with a bootstrapped database.

argv: scenario.json home work_root

A scenario is `{"steps": [...]}`; each step is

  {"kind": "usage", "at": iso, "args": {provider, model, session, report_token, input, output,
                                        cache_write, cache_read, project}}
  {"kind": "gate",  "at": iso, "args": {session, report_token, decisions, profile, project}}

and runs the command function the CLI runs (`cmd_usage_record`, `cmd_gate_record`) on a pinned
clock. The output is `{"steps": [{"stdout": [...], "stderr": [...], "code": n, "snapshot":
{...}}]}`: what the command printed, its exit code, the rows of the canonical event tables, the
row count of every other table, and the files in the spool.

Like `door_reference.py`, this script never opens the DuckDB analytics store and never
redirects file descriptor 1 (see the note there).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import io
import json
import os
import sys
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

for _name in ("numpy", "pandas", "duckdb"):
    try:
        __import__(_name)
    except Exception:  # noqa: BLE001
        pass

CLOCK = ["2030-01-01T00:00:00+00:00"]


class FakeDT(_dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return _dt.datetime.fromisoformat(CLOCK[0])


_dt.datetime = FakeDT

sys.path.insert(
    0, str(Path(__file__).resolve().parents[3]) if "__file__" in globals() else os.getcwd()
)

DB = HOME / "state" / "studio.db"
EVENT_TABLES = {"ai_canonical_events": "event_id", "business_canonical_events": "event_id"}
VOLATILE = {"received_at"}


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
    return "text:" + v


def _spool():
    out = {}
    base = HOME / "events"
    for state in ("spool", "processing", "processed", "failed"):
        d = base / state
        files = {}
        if d.is_dir():
            for f in sorted(d.iterdir()):
                if f.is_file() and f.suffix == ".json":
                    files[f.name] = f.read_text(encoding="utf-8")
        out[state] = files
    return out


def snapshot():
    import sqlite3

    conn = sqlite3.connect(DB)
    try:
        events = {}
        for table, order in EVENT_TABLES.items():
            cur = conn.execute(f"SELECT * FROM {table} ORDER BY {order}")
            names = [d[0] for d in cur.description]
            events[table] = [
                [
                    f"{n}=" + ("<volatile>" if n in VOLATILE else _cell(v))
                    for n, v in zip(names, row)
                ]
                for row in cur.fetchall()
            ]
        counts = {}
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        ).fetchall():
            if name in EVENT_TABLES:
                continue
            counts[name] = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
    finally:
        conn.close()
    return {"events": events, "counts": counts, "spool": _spool()}


def _run(step):
    out, err = io.StringIO(), io.StringIO()
    code = 0
    a = step["args"]
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if step["kind"] == "usage":
                from interfaces.cli.ds_usage import cmd_usage_record

                code = cmd_usage_record(
                    argparse.Namespace(
                        provider=a["provider"],
                        model=a["model"],
                        session=a["session"],
                        report_token=a["report_token"],
                        input_tokens=a["input"],
                        output_tokens=a["output"],
                        cache_write=a.get("cache_write", 0),
                        cache_read=a.get("cache_read", 0),
                        project=a.get("project"),
                    )
                )
            else:
                from interfaces.cli.ds_gate import cmd_gate_record

                code = cmd_gate_record(
                    argparse.Namespace(
                        session=a["session"],
                        report_token=a["report_token"],
                        decisions=a["decisions"],
                        profile=a.get("profile"),
                        project=a.get("project"),
                    )
                )
    except BaseException as exc:  # a traceback is Python's refusal
        code = 1
        err.write(f"RAISED {type(exc).__name__}\n")
    return {
        "stdout": out.getvalue().splitlines(),
        "stderr": err.getvalue().splitlines(),
        "code": code,
    }


def main():
    real_stdout = sys.stdout
    scenario = json.load(open(scenario_file, encoding="utf-8"))
    results = []
    for step in scenario["steps"]:
        CLOCK[0] = step["at"]
        res = _run(step)
        res["snapshot"] = snapshot()
        results.append(res)
    for leftover in ("aggregate_metrics.db", "duckdb_extensions"):
        for base in (HOME / "state", HOME):
            if (base / leftover).exists():
                raise SystemExit(
                    f"the reference opened the DuckDB analytics store ({base / leftover})"
                )
    real_stdout.write(json.dumps({"steps": results}))
    real_stdout.flush()


main()
