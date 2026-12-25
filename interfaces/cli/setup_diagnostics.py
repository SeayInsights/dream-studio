"""dream-studio setup — read-only doctor/check reporting.

Split from interfaces/cli/setup.py (WO-GF-CLI-split). Everything here is
read-only: no file is created, written, or deleted by this module.
"""

from __future__ import annotations

import json

from interfaces.cli.setup_hooks import SETTINGS_JSON
from interfaces.cli.setup_shared import REPO_ROOT, REQUIREMENTS, StepResult, VENV_DIR
from interfaces.cli.setup_steps import step_python_version

# ---------------------------------------------------------------------------
# Diagnostic reports
# ---------------------------------------------------------------------------


def _local_adapter_exclude_report() -> dict:
    """Return local adapter scratch exclude status without writing files."""
    try:
        from core.release.adapter_workspace_hygiene import required_local_exclude_patterns

        exclude_path = REPO_ROOT / ".git" / "info" / "exclude"
        existing = exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""
        configured = {
            line.strip()
            for line in existing.splitlines()
            if line.strip() and not line.startswith("#")
        }
        patterns = list(required_local_exclude_patterns())
        return {
            "available": True,
            "exclude_path": str(exclude_path),
            "patterns": patterns,
            "missing_patterns": [pattern for pattern in patterns if pattern not in configured],
            "local_only": True,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "error": str(exc),
            "local_only": True,
        }


def _schema_compatibility_report() -> dict:
    """Return runtime DB/code compatibility details without creating or migrating the DB."""
    try:
        from interfaces.cli.runtime_preflight import (
            format_schema_compatibility,
            inspect_schema_compatibility,
            schema_compatibility_is_blocking,
        )

        result = inspect_schema_compatibility(repo_root=REPO_ROOT)
        return {
            "available": True,
            "result": result,
            "formatted": format_schema_compatibility(result),
            "blocked": schema_compatibility_is_blocking(result),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "result": {},
            "formatted": "",
            "blocked": False,
            "error": str(exc),
        }


def _print_schema_compatibility() -> bool:
    """Report runtime DB/code compatibility without creating or migrating the DB."""
    report = _schema_compatibility_report()
    if not report["available"]:
        print(f"  [warn] Runtime DB schema compatibility unavailable: {report['error']}")
        return False

    result = report["result"]
    label = "ok" if result.get("severity") == "info" else result.get("severity", "warn")
    print(f"  [{label}] Runtime DB schema compatibility")
    for line in report["formatted"].splitlines():
        print(f"    {line}")
    return bool(report["blocked"])


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def _check_only_json() -> int:
    """Read-only doctor report for operator/dashboard automation."""
    if not REQUIREMENTS.exists():
        print(
            json.dumps(
                {
                    "mode": "check",
                    "read_only": True,
                    "repo_root": str(REPO_ROOT),
                    "ready_for_apply": False,
                    "error": f"requirements.txt not found at {REQUIREMENTS}",
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 1

    results = [step_python_version(emit=False)]
    schema_report = _schema_compatibility_report()
    schema_blocked = bool(schema_report["blocked"])
    adapter_excludes = _local_adapter_exclude_report()
    files = [
        {"label": label, "path": str(path), "exists": path.exists()}
        for label, path in [
            ("requirements.txt", REQUIREMENTS),
            (".venv", VENV_DIR),
            ("settings.json", SETTINGS_JSON),
        ]
    ]
    print(
        json.dumps(
            {
                "mode": "check",
                "read_only": True,
                "repo_root": str(REPO_ROOT),
                "ready_for_apply": all(r.passed for r in results) and not schema_blocked,
                "check_policy": {
                    "blocked_newer_than_code": "advisory_exit_0_for_check",
                },
                "steps": [
                    {"name": r.name, "passed": r.passed, "detail": r.detail} for r in results
                ],
                "files": files,
                "schema_compatibility": schema_report,
                "adapter_workspace_hygiene": adapter_excludes,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _check_only() -> int:
    """Read-only doctor: report prerequisites without writing anything."""
    print("[dream-studio] Doctor check (read-only)")
    print()

    checks = [
        ("Python version", step_python_version),
    ]
    # Validate repo root before anything else
    if not REQUIREMENTS.exists():
        print(f"  ✗ Repo root — requirements.txt not found at {REQUIREMENTS}")
        print("    Run from the repo root: py interfaces/cli/setup.py --check")
        return 1

    results: list[StepResult] = [fn() for _, fn in checks]

    # Report file existence (read-only)
    for label, path in [
        ("requirements.txt", REQUIREMENTS),
        (".venv", VENV_DIR),
        ("settings.json", SETTINGS_JSON),
    ]:
        exists = path.exists()
        marker = "  ✓" if exists else "  ✗"
        print(f"{marker} {label} {'exists' if exists else 'missing'} — {path}")

    for r in results:
        marker = "  ✓" if r.passed else "  ✗"
        suffix = f" ({r.detail})" if r.detail else ""
        print(f"{marker} {r.name}{suffix}")

    adapter_excludes = _local_adapter_exclude_report()
    if adapter_excludes["available"]:
        missing = adapter_excludes["missing_patterns"]
        marker = "  [ok]" if not missing else "  [warn]"
        detail = (
            "configured" if not missing else "missing local-only patterns: " + ", ".join(missing)
        )
        print(f"{marker} Adapter workspace local excludes - {detail}")
    else:
        print(
            "  [warn] Adapter workspace local excludes unavailable - "
            f"{adapter_excludes['error']}"
        )

    schema_blocked = _print_schema_compatibility()
    if schema_blocked:
        print(
            "    setup --check policy: advisory exit 0; treat blocked_newer_than_code "
            "as a readiness blocker for setup --apply, dashboard bootstrap, and migration checks."
        )

    return 0
