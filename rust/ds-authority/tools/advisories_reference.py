"""Run the close advisories through the Python code and print what each answered.

The reference for `rust/ds-authority/tests/close_advisories_parity.rs` (recorded into
`tests/golden/` by `rust/tools/regen-golden.sh`).

argv: db planning_root ids.json

For every work order id: `merge_readiness.verdict_state`, `work_order_execution_caveat` (with
`checks_ran_here` False and True), `work_order_attachment_pressure`, `read_unverified_ledger`,
the close keys the ledger adds (`close_main.unverified_risk_fields`), `_ledger_verdict_mismatch`
over the ledger, and the criteria report with the close keys it adds. A function that raises is
recorded as `{"__error__": <class>}`, which the port must reproduce as an error too.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

db = Path(sys.argv[1])
planning = Path(sys.argv[2])
ids = json.load(open(sys.argv[3], encoding="utf-8"))


def attempt(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - the error class is part of the answer
        return {"__error__": type(exc).__name__}


def main():
    from core.gates import merge_readiness as mr
    from core.work_orders import close_main as cm
    from core.work_orders.verify_persist import read_unverified_ledger

    out = {}
    for wo in ids:
        conn = sqlite3.connect(str(db))
        ledger = attempt(lambda: read_unverified_ledger(wo, planning_root=planning, db_path=db))
        entry = {
            "verdict_state": attempt(
                lambda: mr.verdict_state(wo, db_path=db, planning_root=planning)
            ),
            "caveat_not_run_here": mr.work_order_execution_caveat(
                wo, db_path=db, planning_root=planning, checks_ran_here=False
            ),
            "caveat_ran_here": mr.work_order_execution_caveat(
                wo, db_path=db, planning_root=planning, checks_ran_here=True
            ),
            "attachment_pressure": mr.work_order_attachment_pressure(
                wo, db_path=db, planning_root=planning
            ),
            "ledger": ledger,
            "risk_fields": cm.unverified_risk_fields(wo, planning_root=planning, db_path=db),
            "criteria_report": attempt(lambda: cm.criteria_report_for(conn, wo)),
        }
        if isinstance(ledger, dict) and "__error__" not in ledger:
            entry["ledger_mismatch"] = cm._ledger_verdict_mismatch(
                ledger, wo, planning_root=planning, db_path=db
            )
        report = entry["criteria_report"]
        if isinstance(report, dict) and "__error__" not in report:
            entry["criteria_fields"] = cm.criteria_result_fields(report)
        conn.close()
        out[wo] = entry
    return out


# NATIVE CODE WRITES TO FILE DESCRIPTOR 1 (DuckDB prints a progress bar on a fresh machine).
# Keep the real stdout for the one document this script prints.
sys.stdout.flush()
real_stdout = os.fdopen(os.dup(1), "w", encoding="utf-8")
os.dup2(2, 1)
real_stdout.write(json.dumps(main()))
real_stdout.flush()
