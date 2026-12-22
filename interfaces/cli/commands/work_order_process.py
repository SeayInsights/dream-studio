"""CLI adapter for authority-backed feature and review process evidence."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from core.installed_runtime import resolve_installed_runtime_paths


def run_process_command(
    args: argparse.Namespace, *, source_root: Path, dream_studio_home: Path | None
) -> int:
    from core.work_orders import feature_review_process as process

    db_path = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    ).sqlite_path
    if args.process_action == "status":
        result = process.process_status(args.work_order_id, db_path=db_path)
    elif args.process_action == "due":
        result = {"ok": True, "due": process.due_outcomes(db_path=db_path)}
    else:
        try:
            payload = json.loads(args.file.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            result = {"ok": False, "errors": [f"cannot read JSON evidence: {exc}"]}
        else:
            action = args.process_action
            if action == "brief":
                result = process.save_brief(args.work_order_id, payload, db_path=db_path)
            elif action == "round":
                result = process.save_round_decision(args.work_order_id, payload, db_path=db_path)
            elif action == "real-run":
                result = process.save_real_run(args.work_order_id, payload, db_path=db_path)
            elif action == "release":
                result = process.save_release(args.work_order_id, payload, db_path=db_path)
            else:
                result = process.save_outcome(args.work_order_id, payload, db_path=db_path)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("ok") else 1
