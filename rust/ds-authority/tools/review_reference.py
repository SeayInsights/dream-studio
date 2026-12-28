"""Run the close-time independent-review decisions through the Python code and print the answers.

The reference for `rust/ds-authority/tests/close_review_parity.rs` (recorded into `tests/golden/`
by `rust/tools/regen-golden.sh`).

argv: db planning_root scenario.json

The scenario carries three lists:

  gates     one entry per work order: `{"id": ..., "probe": null | [sha, ...]}`. The gate is
            `close_gates.run_gate_check("independent_review")` with `run_checks=True`; git is
            replaced by the scripted `probe` (what `artifact_envelope.wo_commits_after` would
            have answered: `null` for "cannot tell") and the calls it received are recorded.
  waivers   `waive_stored_unreviewable_verdict` over `{"failures", "ac", "escalated"}`, plus
            `stored_unreviewable_warning` over what was waived.
  refreshes `refresh_stale_review` over `{"ok", "reason", "force", "gate_after", "verify"}`,
            with the order of the calls it made and the `meta` it left.

A function that raises is recorded as `{"__error__": <class>}`.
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
    from core.work_orders import close_main as cm
    from core.work_orders.close_gates import run_gate_check

    script = {g["id"]: g.get("probe") for g in scenario["gates"]}
    calls = []

    def fake_commits_after(sha, project_root, work_order_id, title=None):
        calls.append([sha, work_order_id, title])
        return script[work_order_id]

    envelope_module.wo_commits_after = fake_commits_after
    verify_module.resolve_project_root = lambda work_order_id, db_path: Path("/project")

    gates = {}
    for gate in scenario["gates"]:
        wo = gate["id"]
        calls.clear()
        conn = sqlite3.connect(str(db))
        try:
            outcome = attempt(
                lambda: list(
                    run_gate_check(
                        "independent_review",
                        planning_root=planning,
                        work_order_id=wo,
                        project_id="p",
                        conn=conn,
                        db_path=db,
                    )
                )
            )
        finally:
            conn.close()
        gates[wo] = {"outcome": outcome, "probe_calls": [list(c) for c in calls]}

    waivers = []
    for w in scenario["waivers"]:
        remaining, waived = cm.waive_stored_unreviewable_verdict(
            list(w["failures"]), ac_failures=list(w["ac"]), escalated=w["escalated"]
        )
        waivers.append(
            {
                "remaining": remaining,
                "waived": waived,
                "warning": cm.stored_unreviewable_warning(waived) if waived else None,
            }
        )

    refreshes = []
    for r in scenario["refreshes"]:
        log = []
        meta = {}

        def run_gate(r=r, log=log):
            log.append("gate")
            if r["verify"] == "gate_raise":
                raise RuntimeError("gate read failed")
            return r["gate_after"][0], r["gate_after"][1]

        def verify(r=r, log=log):
            log.append("verify")
            if r["verify"] == "raise":
                raise {"ValueError": ValueError, "OSError": OSError}[r["class"]](r["msg"])
            return None

        ok, reason = cm.refresh_stale_review(
            r["ok"], r["reason"], force=r["force"], run_gate=run_gate, verify=verify, meta=meta
        )
        refreshes.append({"ok": ok, "reason": reason, "log": log, "meta": meta})

    real_stdout.write(
        json.dumps({"gates": gates, "waivers": waivers, "refreshes": refreshes}, sort_keys=False)
    )
    real_stdout.flush()


main()
