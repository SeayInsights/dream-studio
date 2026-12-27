#!/usr/bin/env python3
"""File-backed Work Order CLI for Phase 16B.

Commands in this file read/write only Work Order files. They do not inspect
target repos, open the native runtime DB, or emit runtime events.

WO-GF-CLI-split: this module is now a thin facade. It runs as a script
(``python interfaces/cli/ds_work_order.py``, no package context) as well as
an importable module, so it re-establishes its own REPO_ROOT/sys.path
bootstrap BEFORE importing its siblings — ``ds_work_order_core`` (create/
validate/status/render/record-result/report/regenerate-handoff/decision
commands + the shared safe-output-path helpers),
``ds_work_order_parser`` (build_parser()/main()). Every public and private
name that used to live here is re-exported below so existing imports keep
working unchanged.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.work_orders import (  # noqa: E402
    SUPPORTED_RENDER_TARGETS,
    WorkOrderError,
    create_decision_request,
    decision_status,
    default_storage_root,
    generate_report,
    load_work_order,
    load_work_order_file,
    record_operator_decision,
    record_result,
    regenerate_handoff_prompt,
    render_work_order,
    save_work_order,
    status_summary,
    validate_work_order,
)
from interfaces.cli.ds_work_order_core import (  # noqa: E402
    _assert_safe_handoff_output,
    _is_relative_to,
    _print_validation_errors,
    _safe_handoff_output_roots,
    _storage_root,
    cmd_create,
    cmd_decide,
    cmd_decision_request,
    cmd_record_result,
    cmd_regenerate_handoff,
    cmd_render,
    cmd_report,
    cmd_request_decision,
    cmd_status,
    cmd_validate,
)
from interfaces.cli.ds_work_order_parser import build_parser, main  # noqa: E402

__all__ = [
    "REPO_ROOT",
    # core.work_orders re-exports (kept for backward compatibility)
    "SUPPORTED_RENDER_TARGETS",
    "WorkOrderError",
    "create_decision_request",
    "default_storage_root",
    "decision_status",
    "generate_report",
    "load_work_order",
    "load_work_order_file",
    "record_operator_decision",
    "record_result",
    "regenerate_handoff_prompt",
    "render_work_order",
    "save_work_order",
    "status_summary",
    "validate_work_order",
    # ds_work_order_core
    "_storage_root",
    "_print_validation_errors",
    "_is_relative_to",
    "_safe_handoff_output_roots",
    "_assert_safe_handoff_output",
    "cmd_create",
    "cmd_validate",
    "cmd_status",
    "cmd_render",
    "cmd_record_result",
    "cmd_report",
    "cmd_regenerate_handoff",
    "cmd_decision_request",
    "cmd_request_decision",
    "cmd_decide",
    # ds_work_order_parser
    "build_parser",
    "main",
]

if __name__ == "__main__":
    sys.exit(main())
