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
        help="Verify Claude Code integration health (skills, agents, hooks, routing)",
        description=(
            "Verify Claude Code integration health: dispatcher hooks wired, skills\n"
            "installed and current, agents deployed, routing triggers covered, version\n"
            "current. Use this after `ds integrate install` or before starting a session.\n"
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
            "validity. Use this after migrations or DB-related changes. For Claude Code\n"
            "integration health (skills, agents, hooks, routing), use `ds doctor`."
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

    from integrations.manifest import compute_hash as _compute_hash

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

    from integrations.detector import detect_claude_code
    from integrations.installer.claude_code import ClaudeCodeInstaller
    from integrations.manifest import get_ds_home

    # Plan against the scope the MANIFEST records, not the scope the cwd happens to
    # detect. Standing in the repo, the detector reports `project` (<repo>/.claude) while
    # the manifest describes `user` (~/.claude) -- comparing those two trees matches no
    # path at all, and the first draft of this check duly reported every one of 616 skill
    # files as drifted. A comparison whose paths cannot line up is not a strict check,
    # it is a broken one.
    recorded_scope = str(manifest.get("scope") or "").strip()
    if recorded_scope == "user":
        from core.config.paths import claude_config_root

        config_root, scope = claude_config_root(), "user"
    else:
        detected = detect_claude_code()
        config_root, scope = detected.config_root, detected.scope

    planned = ClaudeCodeInstaller(
        config_root,
        scope,
        ds_home=get_ds_home(),
    ).plan()

    skill_ops = [
        op for op in planned.ops if op.op != "skip" and "skills" in Path(str(op.target)).parts
    ]

    drift: list[str] = []
    for op in skill_ops:
        target = str(op.target)
        was = recorded.get(target)
        if was is None:
            drift.append(target)  # never installed -- a file added since
        elif was != op.source_hash:
            drift.append(target)  # canonical source changed
        elif not Path(target).is_file():
            # THE RECORDED FILE IS GONE. Comparing recorded hash against planned hash
            # answers "has the source changed", never "is the file still there", so an
            # entry present in the manifest and absent from disk matched and read as
            # clean. That is the reported symptom itself -- an install missing the files
            # a mode needs while `ds update` says already_current. Found by the
            # falsification analyst in `ds work-order verify`, then reproduced: deleting
            # ds-analyze/DOMAIN_ANALYZER_GUIDE.md left the drift count unchanged at 34
            # and the deleted file unreported. One stat per skill file is nothing beside
            # the ~1s the plan already costs.
            drift.append(target)
    return drift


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
        # Version stamp matches, but canonical SOURCE may still have drifted from what
        # the manifest recorded at the last install. A hook change (WO-A) or a skill
        # change (WO 789df02b) without a version bump must still trigger re-projection --
        # checking hooks alone is why an install could be missing the files a mode needs.
        from integrations.manifest import read_manifest

        from core.config.paths import claude_config_root

        manifest = read_manifest(
            "claude_code", ds_home=paths.dream_studio_home, config_root=claude_config_root()
        )
        if not manifest:
            # AN UNREADABLE MANIFEST IS NOT A CLEAN ONE. read_manifest swallows
            # JSONDecodeError and OSError into None, so a deleted, truncated or corrupt
            # manifest left `drifted` empty and printed already_current -- and we only
            # reach here because a version stamp exists, meaning an install DID happen.
            # The one state where re-projection is most needed reported clean. Falling
            # through to reinstall is right under either reading of a missing manifest,
            # never-installed or inconsistent. Same contract as the drift function
            # itself: empty means compared-and-clean, never could-not-compare.
            drifted = ["<manifest unreadable: cannot determine drift>"]
        else:
            # Hook drift is computed FIRST and kept. Concatenating both calls in one
            # expression meant a raising skill comparison discarded already-proven hook
            # drift with the left operand and returned 1, so the reinstall that hook
            # drift called for never happened. The previous `or` short-circuited and
            # never had this failure; the concatenation introduced it.
            try:
                drifted = list(_canonical_hook_drift(source_root, manifest))
            except OSError as exc:
                # The HOOK comparison can fail the same way the skill one can -- a
                # PermissionError on read_text, or a handler that disappears between
                # glob() and read_text(). The first cut of this fix guarded only the
                # skill call, so a hook-side fault escaped uncaught and produced exactly
                # the raw traceback this fix exists to prevent, on the other branch.
                # Fixed for one caller and left open for its sibling is the shape this
                # session keeps finding; not repeating it here.
                #
                # Reported separately from the skill fault because nothing is proven yet:
                # there is no partial evidence to proceed on, so this is a hard stop.
                _print(
                    {
                        "ok": False,
                        "error": f"cannot compare canonical hooks against the manifest: {exc}",
                        "error_type": type(exc).__name__,
                        "hint": (
                            "runtime/hooks/meta is incomplete or unreadable, so drift "
                            "cannot be determined. Nothing was installed."
                        ),
                    }
                )
                return 1
            try:
                drifted += _canonical_skill_drift(source_root, manifest)
            except OSError as exc:
                if drifted:
                    # Actionable evidence already in hand: reinstall, and say what could
                    # not be compared rather than discarding the finding.
                    # STDERR, because stdout is this CLI's machine-readable channel and
                    # every command prints exactly ONE JSON document there. Printing the
                    # warning to stdout emitted a second document, so
                    # `json.loads(captured.out)` raised "Extra data" and broke callers
                    # that parse the result -- including two pre-existing tests in
                    # test_version_check.py. A diagnostic must not corrupt the contract
                    # of the channel it is diagnosing.
                    print(
                        json.dumps(
                            {
                                "warning": "skill drift could not be determined",
                                "error": str(exc),
                                "error_type": type(exc).__name__,
                                "proceeding_on": "hook drift already detected",
                                "hook_drift_count": len(drifted),
                            },
                            indent=2,
                        ),
                        file=sys.stderr,
                    )
                else:
                    # PRESENTATION ONLY, and deliberately NOT inside _canonical_skill_drift.
                    # That function raises on purpose: an empty list must mean
                    # compared-and-clean and never could-not-compare, and an earlier draft
                    # swallowed the fault into `[]` and duly reported 0 drift on a tree
                    # holding an uncommitted skill edit. Catching HERE reports the fault
                    # instead of absorbing it -- `ds update` exits non-zero with the same
                    # envelope every other CLI failure uses, rather than a raw traceback,
                    # because ds.py main() catches only RuntimeError, sqlite3.Error and
                    # ValueError and an unreadable canonical tree raises none of those.
                    _print(
                        {
                            "ok": False,
                            "error": (
                                "cannot compare canonical source against the installed "
                                f"manifest: {exc}"
                            ),
                            "error_type": type(exc).__name__,
                            "hint": (
                                "canonical/ is incomplete or unreadable in this checkout, so "
                                "drift cannot be determined. Nothing was installed. Re-run "
                                "from a complete clone."
                            ),
                        }
                    )
                    return 1
        if not drifted:
            _print({"ok": True, "status": "already_current", "version": repo_version})
            return 0
        # else fall through to reinstall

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

    from integrations.detector import detect_claude_code
    from integrations.installer.claude_code import ClaudeCodeInstaller
    from integrations.manifest import get_ds_home

    from core.config.catalog import content_root

    catalog = content_root(source_root)
    canonical_root = catalog / "canonical" if catalog is not None else None
    ds_home = dream_studio_home or get_ds_home()

    try:
        detected = detect_claude_code()
        installer = ClaudeCodeInstaller(
            detected.config_root,
            detected.scope,
            canonical_root=canonical_root,
            ds_home=ds_home,
        )
        install_result = installer.install("execute")
        install_ok = bool(install_result.get("ok", True))

        # When running from a project-scope dir, also update the user-global surface so
        # both projection trees stay in sync.  The project-scope tree has no hook registrations
        # (dispatch consolidation); the user-global tree is the single dispatch surface.
        if install_ok and detected.scope == "project":
            from core.config.paths import claude_config_root

            user_installer = ClaudeCodeInstaller(
                claude_config_root(),
                "user",
                canonical_root=canonical_root,
                ds_home=ds_home,
            )
            user_result = user_installer.install("execute")
            if not user_result.get("ok", True):
                install_result["user_scope_warning"] = user_result
    except Exception as exc:  # noqa: BLE001 — surface the install failure to operator
        install_result = {"ok": False, "error": str(exc), "error_type": type(exc).__name__}
        install_ok = False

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
