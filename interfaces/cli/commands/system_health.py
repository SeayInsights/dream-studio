"""ds system command group — health/status/doctor/validate/migrate subcommands.

Split from interfaces/cli/commands/system.py (WO-GF-CLI-split). The facade at
interfaces/cli/commands/system.py re-exports this module's public+private
surface; interfaces/cli/commands/system_dispatch.py composes register_health()/
dispatch_health() together with the other three group siblings.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from interfaces.cli.cli_utils import _print, _with_conn

# ---------------------------------------------------------------------------
# Parser registration
# ---------------------------------------------------------------------------

#: Commands handled by this group.
HEALTH_COMMANDS = frozenset(
    {
        "status",
        "version",
        "doctor",
        "repair",
        "update",
        "validate",
        "migrate",
        "modules",
        "adapters",
        "router",
        "platform-hardening",
    }
)


def register_health(subcommands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Attach health/status/doctor/validate/migrate subparsers to *subcommands*."""

    subcommands.add_parser("status", help="Show installed runtime status")
    subcommands.add_parser("version", help="Show Dream Studio source/runtime version")

    _doctor_cmd = subcommands.add_parser(
        "doctor",
        help="Verify Studio authority, installed runtime, and adapter health",
        description=(
            "Verify Studio authority and installed runtime health, including whether\n"
            "retired Studio provider hooks remain. Optional catalog agents and skills\n"
            "are not required. Use this after `ds self-install` or adapter changes.\n"
            "For DB-level health (schema version, migrations), use `ds validate`."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _doctor_cmd.add_argument("--fix", action="store_true", help="Attempt to fix failing checks")
    _doctor_cmd.add_argument(
        "--record-counts",
        action="store_true",
        help=(
            "Record the authority's business row counts as the baseline later runs warn "
            "against (the one write a doctor run makes, and only with this flag). Refused "
            "when the counts dropped since the last baseline, unless --accept-drop"
        ),
    )
    _doctor_cmd.add_argument(
        "--accept-drop",
        action="store_true",
        help="With --record-counts: record counts that are lower than the last baseline",
    )
    _doctor_cmd.add_argument(
        "mode",
        nargs="?",
        default=None,
        help=(
            "Optional mode.  Supported values:\n"
            "  dashboard-truth  Run live-authority invariant checks against the SQLite DB."
        ),
    )

    subcommands.add_parser("repair", help="Plan repair actions without mutating state")

    _update_cmd = subcommands.add_parser("update", help="Update Dream Studio integration pack")
    _update_cmd.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="Show what would change without installing",
    )

    subcommands.add_parser(
        "validate",
        help="Verify DB health (schema version, migrations, module profiles)",
        description=(
            "Verify DB health: schema version, migration completeness, module profile\n"
            "validity. Use this after migrations or DB-related changes. For installed\n"
            "runtime and adapter health, use `ds doctor`."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    subcommands.add_parser("adapters", help="Show adapter status")
    subcommands.add_parser("modules", help="Show module profile status")
    subcommands.add_parser("router", help="Show adapter router status")
    subcommands.add_parser("platform-hardening", help="Show platform hardening status")

    migrate_cmd = subcommands.add_parser(
        "migrate", help="Manage migration activation state on the live authority DB"
    )
    migrate_sub = migrate_cmd.add_subparsers(dest="migrate_subcommand", required=True)
    migrate_sub.add_parser("status", help="Show merged-but-not-activated migrations")
    migrate_sub.add_parser(
        "init",
        help=(
            "Create a new, empty authority at the released schema. In a home that has had "
            "an install, only when DREAM_STUDIO_CREATE_AUTHORITY names its path."
        ),
    )
    migrate_activate_cmd = migrate_sub.add_parser(
        "activate",
        help="Apply pending-activation migrations (operator-invoked; creates backup first)",
    )
    migrate_activate_cmd.add_argument(
        "--db-path",
        default=None,
        dest="db_path",
        help="Override live DB path (default: ~/.dream-studio/state/studio.db)",
    )
    migrate_activate_cmd.add_argument(
        "--confirm",
        action="store_true",
        default=False,
        help="Skip interactive confirmation prompt and apply immediately",
    )


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def dispatch_health(
    args: argparse.Namespace,
    *,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Route a health/status/doctor/validate/migrate command to its implementation."""
    from core.installed_runtime import adapter_router_status
    from core.module_profiles import module_profiles
    from core.shared_intelligence.platform_hardening import platform_hardening_summary

    if args.command == "status":
        from core.health.status import get_runtime_status

        return _print(
            get_runtime_status(source_root=source_root, dream_studio_home=dream_studio_home)
        )

    if args.command == "version":
        return _print(_version_status(source_root=source_root, dream_studio_home=dream_studio_home))

    if args.command == "doctor":
        _doctor_mode = getattr(args, "mode", None)
        if _doctor_mode == "dashboard-truth":
            from core.gates.dashboard_truth import run_dashboard_truth
            from interfaces.cli.ds import resolve_installed_runtime_paths

            _dt_paths = resolve_installed_runtime_paths(
                source_root=source_root,
                dream_studio_home=dream_studio_home,
            )
            _dt_result = run_dashboard_truth(_dt_paths.sqlite_path)
            for _inv in _dt_result["results"]:
                _status = "PASS" if _inv["passed"] else "FAIL"
                _err = f" — {_inv['error']}" if _inv["error"] else ""
                print(f"[dashboard-truth] {_status}: {_inv['name']}{_err}")
            if not _dt_result["ok"]:
                print("[dashboard-truth] OVERALL: FAIL — one or more invariants failed")
                return 1
            print("[dashboard-truth] OVERALL: PASS")
            return 0
        report = _doctor_status(
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            fix=getattr(args, "fix", False),
            record_counts=getattr(args, "record_counts", False),
            accept_drop=getattr(args, "accept_drop", False),
        )
        _print(report)
        # Exit 1 when business data may be at risk (core.health.authority_data warnings,
        # an installed-app mismatch, or a refused --record-counts); other findings keep
        # the status field as their signal.
        return 1 if report.get("authority_attention") else 0

    if args.command == "update":
        return _update_command(
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            dry_run=getattr(args, "dry_run", False),
        )

    if args.command == "repair":
        return _print(_repair_plan(source_root=source_root, dream_studio_home=dream_studio_home))

    if args.command == "validate":
        return _print(
            _validate_status(source_root=source_root, dream_studio_home=dream_studio_home)
        )

    if args.command == "migrate":
        return _migrate_command(args)

    if args.command == "modules":
        return _print(module_profiles())

    if args.command in {"adapters", "router"}:
        return _with_conn(
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            callback=lambda conn: adapter_router_status(
                conn,
                source_root=source_root,
                dream_studio_home=dream_studio_home,
            ),
        )

    if args.command == "platform-hardening":
        return _with_conn(
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            callback=platform_hardening_summary,
        )

    return 1


# ---------------------------------------------------------------------------
# Implementation helpers
# ---------------------------------------------------------------------------


def _version_status(*, source_root: Path, dream_studio_home: Path | None) -> dict[str, Any]:
    from core.health.version import get_version

    return get_version(source_root=source_root, dream_studio_home=dream_studio_home)


# One copy of each doctor check: these live in core.health.doctor_checks and are
# re-exported here for the names callers and tests already import from this module.
from core.health.doctor_checks import (  # noqa: E402, F401
    _check_agents_installed,
    _check_dispatcher_hooks,
    _check_failed_events,
    _check_version_current,
)


def _get_expected_skill_ids(source_root: Path) -> list[str]:
    """Derive expected Claude Code skill IDs from the optional catalog."""
    from core.config.catalog import content_root

    catalog = content_root(source_root)
    if catalog is None:
        return []
    skills_dir = catalog / "canonical" / "skills"
    if not skills_dir.is_dir():
        return []
    ids = [
        (d.name if d.name.startswith("ds-") else f"ds-{d.name}")
        for d in sorted(skills_dir.iterdir())
        if d.is_dir() and (d / "SKILL.md").is_file()
    ]
    return ids


def _check_skills_installed(claude_dir: Path, source_root: Path | None = None) -> dict[str, Any]:
    """Return skills install status — checks all canonical skill IDs."""
    expected = _get_expected_skill_ids(source_root) if source_root is not None else []
    try:
        skills_dir = claude_dir / "skills"
        installed = [sid for sid in expected if (skills_dir / sid / "SKILL.md").is_file()]
        missing = [sid for sid in expected if sid not in installed]
        return {"total_expected": len(expected), "installed": len(installed), "missing": missing}
    except Exception:
        return {"total_expected": len(expected), "installed": 0, "missing": expected}


def _doctor_status(
    *,
    source_root: Path,
    dream_studio_home: Path | None,
    fix: bool = False,
    record_counts: bool = False,
    accept_drop: bool = False,
) -> dict[str, Any]:
    from core.health.doctor import run_doctor_checks

    if fix:
        # Refreshing the platform profile is a write; a plain `ds doctor` is read-only.
        from core.config.platform import ensure_platform_recorded

        ensure_platform_recorded()
    return run_doctor_checks(
        source_root=source_root,
        dream_studio_home=dream_studio_home,
        fix=fix,
        record_counts=record_counts,
        accept_drop=accept_drop,
    )


#: Source trees whose files the hooks actually execute, and the label each drift is
#: reported under. The LIB was missing, and it is where every enforcement decision lives.
_HOOK_SOURCE_TREES = (
    ("meta", ("runtime", "hooks", "meta")),
    ("lib", ("runtime", "lib")),
)


def _canonical_hook_drift(source_root: Path, manifest: dict) -> list[str]:
    """Hook files whose canonical source has changed since the last install.

    The manifest records content_hash = hash(canonical_source) at install time. If the
    canonical source has since been updated (a bug fix without a version bump, say), the
    hashes differ and re-projection is required. An empty list means compared and clean.

    THE SHARED LIBRARY WAS INVISIBLE HERE. The manifest index filtered entries with
    ``"hooks" in p and "meta" in p``, and the walk covered ``runtime/hooks/meta/*.py``
    only -- so ``runtime/lib/enforcement.py``, which holds EVERY enforcement decision the
    hooks make, was excluded from both. A fix to that library therefore did not reach an
    existing install: ``ds update`` compared the meta handlers, found them identical, and
    printed ``already_current``.

    Measured 2026-09-07: the user-scope projection at ``~/.claude/hooks/runtime/lib/
    enforcement.py`` was stale AND firing -- the operator's live sessions were running an
    enforcement library without that day's fail-open fix, while ``ds update --dry-run``
    reported exactly one drifted file (a meta handler that happened to change in the same
    session). Had only the library changed, it would have reported none. This is the same
    silence as the skill case in ``_canonical_skill_drift`` below, one directory over.

    Drift is labelled ``meta/<name>`` or ``lib/<name>`` so a report names which tree, since
    the two are indexed by filename and a bare name cannot say.
    """
    # Index manifest by filename for hook meta files (ignore duplicates — first match wins)
    meta_hashes: dict[str, str] = {}
    #: name -> the installed path, so drift can be measured against the FILE and not only
    #: against the manifest's cached hash. See the note in the walk below.
    meta_paths: dict[str, str] = {}
    for entry in manifest.get("files", []):
        if entry.get("operation") == "skip":
            continue
        p = entry.get("path", "")
        # Any installed .py under a hooks tree, in either projection: the meta handlers AND
        # the shared library they import. Requiring "meta" in the path excluded the library.
        if "hooks" in p and p.endswith(".py") and "__init__" not in p:
            name = Path(p).name
            if name not in meta_hashes:
                meta_hashes[name] = entry.get("content_hash", "")
                meta_paths[name] = p

    import hashlib

    def _compute_hash(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    drift: list[str] = []
    for label, parts in _HOOK_SOURCE_TREES:
        tree = source_root.joinpath(*parts)
        if not tree.is_dir():
            continue
        for handler in sorted(tree.glob("*.py")):
            if handler.name == "__init__.py":
                continue
            recorded = meta_hashes.get(handler.name, "")
            if not recorded:
                # Never installed under this name: not drift, and not this check's
                # business -- _canonical_skill_drift owns never-installed files.
                continue
            canonical_hash = _compute_hash(handler.read_text(encoding="utf-8"))

            # COMPARE AGAINST THE INSTALLED FILE, not only the manifest's recorded hash.
            # The manifest hash is a CACHE of what was installed, and it can go stale while
            # the file is correct: measured 2026-09-08, `ds update` wrote a fresh
            # enforcement.py to ~/.claude and left the entry recording the old hash, so
            # `ds update --dry-run` reported the same drift forever. An operator who runs
            # the prescribed fix, succeeds, and is told again to run it learns to ignore the
            # signal -- the unachievable-remedy shape. The file cannot go stale about
            # itself, so it is the better witness, and this is the same comparison
            # `_check_hook_freshness` already makes.
            installed = Path(meta_paths.get(handler.name, ""))
            if installed.is_file():
                try:
                    installed_hash = _compute_hash(installed.read_text(encoding="utf-8"))
                except OSError:
                    installed_hash = None
                if installed_hash is not None:
                    if installed_hash != canonical_hash:
                        drift.append(f"{label}/{handler.name}")
                    continue
            elif meta_paths.get(handler.name):
                # Recorded as installed and now absent: drift, and the reported symptom
                # that motivated the skill-drift work.
                drift.append(f"{label}/{handler.name}")
                continue

            # No usable installed file to read (unreadable, or no path recorded): fall back
            # to the cached hash rather than reporting clean on no evidence.
            if canonical_hash != recorded:
                drift.append(f"{label}/{handler.name}")
    return drift


def _canonical_skill_drift(source_root: Path, manifest: dict) -> list[str]:
    """Installed skill files whose canonical source changed, or that were never installed.

    THE GAP THIS CLOSES. When the VERSION stamp matched, ``ds update`` consulted only
    ``_canonical_hook_drift`` -- which filters entries to hook meta handlers -- and
    otherwise printed ``already_current`` and installed nothing. So a SKILL change
    without a version bump never reached an existing install: a new mode file, a new
    section in a SKILL.md, a corrected routing table. Operator report: another Dream
    Studio install "couldn't do the reviews because it didn't have some of the files
    needed". Same class of silence as the hook case this sits beside -- closed once for
    hooks, left open for the much larger skill tree.

    The manifest already records ``content_hash`` for every installed file, so the data
    was there and nothing read it. The comparison drives the installer's own ``plan()``
    rather than re-deriving the canonical-to-installed path mapping, because a second
    copy of that mapping would drift from the first -- which is the defect one level up.

    Returns the drifted or never-installed target paths. An empty list means compared and
    clean, and never "the comparison could not run": a planning fault propagates instead
    of being swallowed into a false all-clear. That swallow is exactly how the first
    draft reported 0 drift on a tree holding an uncommitted skill edit -- an argument
    mismatch raised, a broad `except` ate it, and `[]` read as clean.

    There is deliberately no "planned nothing" sentinel. An earlier draft returned one,
    and an independent test run proved the branch unreachable: a tree with no skills
    fails in ``compile_pack`` long before the plan could come back empty. A guard whose
    condition cannot occur is not caution, it is dead code that reads like a guarantee.
    """
    from core.config.catalog import content_root

    if content_root(source_root) is None:
        return []

    recorded: dict[str, str] = {}
    for entry in manifest.get("files", []):
        if entry.get("operation") == "skip":
            continue
        path = str(entry.get("path", ""))
        if path:
            recorded[path] = str(entry.get("content_hash", ""))

    return []


def _update_command(
    *, source_root: Path, dream_studio_home: Path | None, dry_run: bool = False
) -> int:
    """Implement ``ds update [--dry-run]``.

    A2.8: replaced the legacy ``subprocess.run(['ds', 'integrate', 'install',
    'claude_code', '--execute'])`` self-shell-out with a direct in-process
    call to ``ClaudeCodeInstaller.install('execute')`` — same pattern as
    the ``ds integrate install`` command path uses today. The shell-out
    spawned a fresh Python interpreter that re-imported the whole CLI
    just to run code that lives in the same process; the direct call
    skips the interpreter overhead, keeps tracebacks intact, and lets
    callers patch the installer with ``unittest.mock``.
    """
    from interfaces.cli.ds import resolve_installed_runtime_paths

    paths = resolve_installed_runtime_paths(
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    repo_file = source_root / "VERSION"
    installed_file = paths.dream_studio_home / "state" / "installed-version"

    repo_version = repo_file.read_text(encoding="utf-8").strip() if repo_file.is_file() else None
    if repo_version is None:
        _print({"ok": False, "error": "VERSION file not found in source root"})
        return 1

    from core.config.paths import installed_version as _installed_version

    installed_version = _installed_version(paths.dream_studio_home)[0]

    drifted: list[str] = []
    if installed_version == repo_version:
        _print({"ok": True, "status": "already_current", "version": repo_version})
        return 0

    if dry_run:
        # Report WHY. Reaching here with drifted set means the versions are equal, and
        # "from 155 to 155" describes nothing an operator can act on -- the reinstall is
        # driven by changed source, not by a version bump.
        report = {
            "ok": True,
            "status": "update_available",
            "from": installed_version,
            "to": repo_version,
            "dry_run": True,
            "would_run": "ds integrate install claude_code --execute",
        }
        if drifted:
            report["reason"] = "canonical source drifted from the installed manifest"
            report["drifted_file_count"] = len(drifted)
            report["drifted_sample"] = drifted[:5]
        _print(report)
        return 0

    install_result: dict[str, Any] = {"ok": True}
    install_ok = True

    install_output = json.dumps(install_result, indent=2, sort_keys=True)

    from core.config.paths import is_source_checkout

    # Run from an installed app, the marker ("<version> <sha>") belongs to `ds self-install`.
    if install_ok and is_source_checkout():
        installed_file.parent.mkdir(parents=True, exist_ok=True)
        installed_file.write_text(repo_version + "\n", encoding="utf-8")

    _print(
        {
            "ok": install_ok,
            "status": "updated" if install_ok else "install_failed",
            "from": installed_version,
            "to": repo_version,
            "changes": install_output,
        }
    )
    return 0 if install_ok else 1


def _repair_plan(*, source_root: Path, dream_studio_home: Path | None) -> dict[str, Any]:
    doctor = _doctor_status(source_root=source_root, dream_studio_home=dream_studio_home)
    actions = []
    if not doctor["checks"]["sqlite_exists"]:
        actions.append("Run ds install --home <explicit-home> --rehearsal for rehearsal setup.")
    if not doctor["checks"]["module_profiles_valid"]:
        actions.append("Review module profile validation errors before runtime update.")
    return {
        "model_name": "dream_studio_repair_plan",
        "derived_view": True,
        "primary_authority": False,
        "repair_executed": False,
        "mutation_authorized": False,
        "delete_authorized": False,
        "actions": actions,
        "status": "pass" if not actions else "attention_required",
        "rollback_guidance": "No rollback required; this command is plan-only.",
    }


def _validate_status(*, source_root: Path, dream_studio_home: Path | None) -> dict[str, Any]:
    from core.health.validate import run_validation

    return run_validation(source_root=source_root, dream_studio_home=dream_studio_home)


def _migrate_command(args: argparse.Namespace) -> int:
    from core.config.sqlite_bootstrap import activate_pending_migrations, pending_migrations_info

    # Activation state belongs to an authority, so "pending" is asked of the one this
    # command acts on: --db-path when given, else the default authority.
    db_path = Path(args.db_path).resolve() if getattr(args, "db_path", None) else None

    if args.migrate_subcommand == "status":
        pending = pending_migrations_info(db_path)
        if not pending:
            return _print(
                {"ok": True, "pending_count": 0, "message": "All merged migrations are activated."}
            )
        return _print(
            {
                "ok": True,
                "pending_count": len(pending),
                "message": (
                    f"{len(pending)} merged migration(s) await activation on the live authority."
                    " Run `ds migrate activate --confirm` to apply."
                ),
                "pending_migrations": pending,
            }
        )

    if args.migrate_subcommand == "init":
        # The deliberate way to start over. bootstrap_database's guard decides: a home that
        # never had an authority creates one, a home that had an install only with
        # DREAM_STUDIO_CREATE_AUTHORITY naming this file. Released migrations only.
        from core.config.database import _default_db_path
        from core.config.paths import home_dir
        from core.config.sqlite_bootstrap import (
            CREATE_AUTHORITY_ENV,
            bootstrap_database,
            has_authority_schema,
            is_unreadable_database,
            move_aside_first,
        )

        target = db_path or _default_db_path()
        if target.is_file() and is_unreadable_database(target):
            _print(
                {
                    "ok": False,
                    "error": (
                        f"{target} is not a readable SQLite database, and `migrate init` "
                        "creates an authority only where there is none: "
                        f"{move_aside_first(target)}, then run `migrate init` again."
                    ),
                }
            )
            return 1
        if target.is_file() and has_authority_schema(target):
            _print(
                {"ok": False, "error": f"{target} already holds an authority; nothing to create."}
            )
            return 1
        target.parent.mkdir(parents=True, exist_ok=True)
        version = bootstrap_database(target)
        home = home_dir()
        return _print(
            {
                "ok": True,
                "created": str(target),
                "schema_version": version,
                "next": (
                    f"unset {CREATE_AUTHORITY_ENV} now, so nothing else creates an authority "
                    f"by mistake, and record this authority's counts as the baseline with "
                    f"`ds --home {home} doctor --record-counts`."
                ),
            }
        )

    if args.migrate_subcommand == "activate":
        pending = pending_migrations_info(db_path)
        if not pending:
            return _print(
                {"ok": True, "applied": [], "message": "No pending migrations to activate."}
            )

        if not getattr(args, "confirm", False):
            print(f"\n  {len(pending)} migration(s) will be applied to the live authority DB:\n")
            for m in pending:
                print(f"    [{m['version']}] {m['description']}")
            print("\n  A backup will be created before applying.")
            print("  Re-run with --confirm to proceed.\n")
            return 0

        result = activate_pending_migrations(db_path)
        return _print(result)

    return 1
