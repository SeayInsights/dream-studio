"""Run the executing close gates through the Python code and print what each answered.

The reference for `rust/ds-authority/tests/close_exec_parity.rs` (recorded into `tests/golden/`
by `rust/tools/regen-golden.sh`).

argv: db planning_root scenario.json

Each scenario case is `{"id": work order, "mode": "gate" | "eval", ...}`:

  gate   `close_gates.run_gate_check(case["gate"], run_checks=True)`
  eval   `close_gates._evaluate_gates(pre_gate=case["pre"], post_gate=case["post"])`

Git is replaced by the case's scripted `probe` (what `artifact_envelope.wo_commits_after` would
answer: `null` for "cannot tell"), the TEST-CHECK run by `case["tests"]` ("pass" or "fail", an
answer `run_executable_checks` would give). The probe's calls and the number of test runs are
recorded beside the outcome. A function that raises is recorded as `{"__error__": <class>}`.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

db = Path(sys.argv[1])
planning = Path(sys.argv[2])
scenario = json.load(open(sys.argv[3], encoding="utf-8"))

# A native extension may write to file descriptor 1; keep the real stdout for the one document.
sys.stdout.flush()
real_stdout = os.fdopen(os.dup(1), "w", encoding="utf-8")
os.dup2(2, 1)


def attempt(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - the error class is part of the answer
        return {"__error__": type(exc).__name__}


def main():
    import core.work_orders.artifact_envelope as envelope_module
    import core.work_orders.verify as verify_module
    from core.work_orders import close_gates as cg

    script = {c["id"]: c.get("probe") for c in scenario["cases"]}
    mode = {c["id"]: c.get("tests", "pass") for c in scenario["cases"]}
    calls = []
    test_runs = []

    def fake_commits_after(sha, project_root, work_order_id, title=None):
        calls.append([sha, work_order_id, title])
        return script[work_order_id]

    def fake_run_executable_checks(tasks, db_path, project_root=None):
        test_runs.append(1)
        passed = mode[CURRENT[0]] == "pass"
        check = {"kind": "TEST-CHECK", "expr": "x", "passed": passed}
        if not passed:
            check["error"] = "boom"
        return {"a task": [check]}

    CURRENT = [""]
    envelope_module.wo_commits_after = fake_commits_after
    verify_module.resolve_project_root = lambda work_order_id, db_path: Path("/project")
    verify_module.run_executable_checks = fake_run_executable_checks

    out = {}
    for case in scenario["cases"]:
        wo = case["id"]
        CURRENT[0] = wo
        calls.clear()
        test_runs.clear()
        conn = sqlite3.connect(str(db))
        try:
            if case["mode"] == "gate":
                outcome = attempt(
                    lambda: list(
                        cg.run_gate_check(
                            case["gate"],
                            planning_root=planning,
                            work_order_id=wo,
                            project_id=case["project"],
                            conn=conn,
                            db_path=db,
                        )
                    )
                )
            else:
                outcome = attempt(
                    lambda: cg._evaluate_gates(
                        conn,
                        pre_gate=case.get("pre"),
                        post_gate=case.get("post"),
                        work_order_id=wo,
                        project_id=case["project"],
                        planning_root=planning,
                        db_path=db,
                    )
                )
        finally:
            conn.close()
        out[wo] = {
            "outcome": outcome,
            "probe_calls": [list(c) for c in calls],
            "test_runs": len(test_runs),
        }

    real_stdout.write(json.dumps(out))
    real_stdout.flush()


main()
