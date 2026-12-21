"""ClaudeCodeInstaller — plan/install orchestration for the Claude Code
integration installer.

WO-GF-CONTROL-INSTALL-split: see claude_code.py facade docstring.
"""

from __future__ import annotations

import json
import platform
import stat
from pathlib import Path
from typing import Any, Literal

from integrations.compiler.claude_code import (
    CLAUDE_MD_REFUSED,
    compile_pack,
    merge_claude_md,
)
from integrations.compiler.reviewers import (
    PREFIX,
    project_reviewer_files,
    resolve_agent_names,
    resolve_seat_assignment,
    seat_name_for_file,
    set_model_alias,
)
from integrations.installer.base import FileOp, FileOpPlan, InstallerBase, RefusalError
from integrations.installer.file_ops import (
    atomic_copy,
    atomic_write,
    backup_before_write,
    file_newline,
)
from integrations.manifest import (
    build_manifest,
    compute_hash,
    get_ds_home,
    read_manifest,
    write_manifest,
)
from integrations.targets.claude_code.settings_merge import (
    dedup_hooks_by_normalized_command,
    load_settings,
    merge_settings,
    purge_all_hook_registrations,
    purge_legacy_hooks,
    purge_read_posttooluse_matcher,
    purge_superseded_ds_hooks,
    settings_to_json,
)
from integrations.targets.claude_code.settings_merge import DS_HOOK_FILES

from .claude_code_fileops import (
    _collect_hook_file_ops,
    _collect_skill_dir_ops,
    _interpolate_hook_modules,
    _interpolate_hooks_dir,
    _prune_empty_ancestors,
)
from .claude_code_launcher import _first_run_guide, _get_ds_version, _write_global_launcher
from .claude_code_shared import (
    _REPO_ROOT,
    _app_python,
    _compute_file_hash_chunked,
    _python_cmd,
)
from .claude_code_fileops import (
    MODULE_FOR_HOOK_FILE,
    RETIRED_STUB_MARKER,
    is_retired_stub,
)

#: What a retired copied hook entry point becomes (see _stale_hook_copy_ops).
RETIRED_HOOK_STUB = (
    f"{RETIRED_STUB_MARKER}\n"
    "import sys\n"
    "\n"
    "print(\n"
    '    "[dream-studio] Hooks now run from the installed Dream Studio app. "\n'
    '    "Restart this Claude Code session to load them."\n'
    ")\n"
    "sys.exit(0)\n"
)

#: The retired ENFORCEMENT entry points. Exiting 0 would switch enforcement off in every
#: session that started before the install, so these hand the call to the installed
#: module: same stdin and arguments, its stdout, stderr and exit code.
_ENFORCE_FILES = frozenset(
    {"runtime/hooks/meta/on-edit-enforce.py", "runtime/hooks/meta/on-stop-enforce.py"}
)

_ENFORCE_HANDOFF_STUB = """{marker}
# A Claude Code session that started before Dream Studio moved to its installed app still
# calls this path. Enforcement must not switch off under it, so the call is handed to the
# installed module with the same stdin and arguments, and its answer is returned as is.
import sys
from subprocess import run

APP_PYTHON = {python!r}
MODULE = {module!r}

data = sys.stdin.buffer.read()
try:
    proc = run(
        [APP_PYTHON, "-I", "-X", "utf8", "-m", MODULE, *sys.argv[1:]],
        input=data,
        capture_output=True,
    )
except OSError as exc:
    sys.stderr.write(
        f"[dream-studio] {{MODULE}} could not run from the installed app ({{exc}}). "
        "Restart this Claude Code session to load the installed hooks.\\n"
    )
    sys.exit(0)
sys.stdout.buffer.write(proc.stdout)
sys.stderr.buffer.write(proc.stderr)
sys.exit(proc.returncode)
"""


def _retired_stub_for(rel: str) -> str:
    """The stub that replaces the copied entry point *rel* (relative to hooks/)."""
    if rel in _ENFORCE_FILES:
        return _ENFORCE_HANDOFF_STUB.format(
            marker=RETIRED_STUB_MARKER, python=_app_python(), module=MODULE_FOR_HOOK_FILE[rel]
        )
    return RETIRED_HOOK_STUB


_is_retired_stub = is_retired_stub


def already_on_disk(op: FileOp) -> bool:
    """Whether *op*'s target already holds exactly what *op* would write.

    The one comparison the executor and the dry run share. It reads the file: a recorded
    manifest hash says what was written once, not what is there now, and `ds uninstall`
    (or an operator) may have changed the file since. Text targets are read back as text
    (atomic_write writes platform newlines) and compared with the content to be written;
    copies compare bytes with their source.
    """
    if not op.target.is_file():
        return False
    try:
        if op.source_content is not None:
            # Compared as text, both sides newline-normalized: what would be written.
            return op.target.read_text(encoding="utf-8") == op.source_content
        if op.source_path is not None:
            return _compute_file_hash_chunked(op.target) == _compute_file_hash_chunked(
                op.source_path
            )
    except (OSError, UnicodeDecodeError):
        return False
    return False


def will_change(op: FileOp) -> bool:
    """Whether executing *op* changes anything: the executor's own comparison."""
    if op.op in ("skip", "keep"):
        return False
    if op.op == "delete":
        return op.target.exists()
    return not already_on_disk(op)


def _post_install_validate(config_root: Path, settings_path: Path) -> dict[str, Any]:
    """Lightweight post-install validation — checks installed artifacts directly."""
    skills_dir = config_root / "skills"
    skills_found = (
        [d.name for d in skills_dir.iterdir() if d.is_dir() and (d / "SKILL.md").is_file()]
        if skills_dir.is_dir()
        else []
    )
    agents_dir = config_root / "agents"
    agents_found = [f.stem for f in agents_dir.glob("*.md")] if agents_dir.is_dir() else []
    dispatcher_ok = False
    if settings_path.is_file():
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8"))
            for entry in data.get("hooks", {}).get("UserPromptSubmit", []):
                for h in entry.get("hooks", []):
                    cmd = h.get("command", "")
                    if (
                        "dispatch/hooks.py" in cmd
                        or "dispatch\\hooks.py" in cmd
                        or "runtime/dispatch/hooks" in cmd
                        or "runtime.dispatch.hooks" in cmd
                        or "'dispatch'/'hooks.py'" in cmd
                    ):
                        dispatcher_ok = True
                        break
        except Exception:
            pass
    return {
        "skills_found": len(skills_found),
        "agents_found": len(agents_found),
        "dispatcher_hooks_ok": dispatcher_ok,
        "pass": len(skills_found) > 0 and dispatcher_ok,
    }


def _skill_id_from_dir_name(dirname: str) -> str:
    """Convert canonical/skills/ directory name to Claude Code skill_id."""
    return dirname if dirname.startswith("ds-") else f"ds-{dirname}"


class ClaudeCodeInstaller(InstallerBase):
    def __init__(
        self,
        config_root: Path,
        scope: str,
        *,
        canonical_root: Path | None = None,
        ds_home: Path | None = None,
        git_repo_root: Path | None = None,
        purge_retired_hooks: bool = False,
        skip_hook_install: bool = False,
        agents: list[str] | None = None,
        hook_mode: Literal["module", "files"] | None = None,
    ):
        """*agents*, if given, narrows which of the round table's `review-*.md`
        reviewers land in step 5/5b below to that subset (seat name or slug -- see
        `resolve_agent_names`) -- the same parameter `SpecialistAgentsInstaller` and
        `CodexAgentsInstaller` already take, wired here too so a mixed roster (nine
        seats on Claude, one on Codex) is reachable on THIS tool as well, not just
        the other three. Every other agent profile under canonical/agents/ (Dream
        Studio's ~45 domain specialists) is unaffected -- this flag has only ever
        meant "the round table's reviewers", never the whole bench.

        *hook_mode* picks how hooks run. "module": settings.json runs the app's own
        interpreter on the installed modules (`<python> -I -X utf8 -m runtime.dispatch.hooks`),
        nothing is copied into <config_root>/hooks, and copies a previous install recorded
        in this root's manifest are removed. "files": the projection this installer has
        always written (hook files copied under <config_root>/hooks, with the
        .ds-source-root sidecar putting the checkout on sys.path). None picks "module"
        when running from an installed app and "files" from a source checkout, whose
        packages a bare interpreter cannot import.
        """
        if hook_mode is None:
            from core.config.paths import is_source_checkout

            hook_mode = "files" if is_source_checkout() else "module"
        if hook_mode not in ("module", "files"):
            raise ValueError(f"hook_mode must be 'module' or 'files', got {hook_mode!r}")
        self.hook_mode = hook_mode
        self.config_root = config_root
        self.scope = scope
        self.canonical_root = canonical_root
        self.ds_home = ds_home
        self.git_repo_root = git_repo_root
        self.purge_retired_hooks = purge_retired_hooks
        self.skip_hook_install = skip_hook_install
        self.agents = agents
        self._allowed_reviewer_names: frozenset[str] | None = (
            frozenset(p.name for p in resolve_agent_names(agents, repo_root=git_repo_root))
            if agents is not None
            else None
        )

    def _get_source_root(self) -> Path:
        """Resolve source root (repo root) for VERSION and canonical/ lookups."""
        if self.canonical_root is not None:
            return self.canonical_root.parent
        return _REPO_ROOT

    def _refuse_files_mode_into_an_app_home(self) -> None:
        """A checkout's files-mode install must not rewire a self-installed home.

        It rewrote <home>/bin/ds.cmd back to the checkout, overwrote installed-version
        without the app's sha and registered every hook a second time as a copied file.
        """
        if self.hook_mode != "files":
            return
        current = get_ds_home(self.ds_home) / "app" / "current"
        if current.exists() or current.is_symlink() or current.is_junction():
            raise RefusalError(
                f"{get_ds_home(self.ds_home)} is managed by `ds self-install` "
                f"({current} exists), and this ds runs from a source checkout. Install the "
                "integration from the app instead: `ds self-install --config-root "
                f"{self.config_root} --execute` (or `{get_ds_home(self.ds_home) / 'bin' / 'ds'} "
                f"integrate install claude_code --config-root {self.config_root} --execute`)."
            )

    def plan(self) -> FileOpPlan:
        self._refuse_files_mode_into_an_app_home()
        if self.canonical_root is None:
            from core.config.catalog import content_root

            catalog_source = content_root(_REPO_ROOT)
            canonical_root = (
                catalog_source / "canonical"
                if catalog_source is not None
                else _REPO_ROOT / "canonical"
            )
        else:
            catalog_source = self.canonical_root.parent
            canonical_root = self.canonical_root
        pack = compile_pack(canonical_root if catalog_source is not None else None)
        ops: list[FileOp] = []
        ds_home = get_ds_home(self.ds_home)
        backup_base = self.backup_root(ds_home)

        # 1. Full skill directory sync — every file under canonical/skills/<pack>/
        skills_src_dir = canonical_root / "skills"
        skill_targets: set[str] = set()
        if catalog_source is not None and skills_src_dir.is_dir():
            for skill_dir in sorted(skills_src_dir.iterdir()):
                if not skill_dir.is_dir() or not (skill_dir / "SKILL.md").is_file():
                    continue
                skill_id = _skill_id_from_dir_name(skill_dir.name)
                target_dir = self.config_root / "skills" / skill_id
                # repo_root: the skill's registered support trees (templates/security for
                # ds-security) ship inside it too. In an installed app that root is code_root(),
                # where the wheel carries templates/**.
                skill_ops = _collect_skill_dir_ops(
                    skill_dir, target_dir, skill_id, backup_base, repo_root=canonical_root.parent
                )
                ops.extend(skill_ops)
                skill_targets.update(str(op.target) for op in skill_ops)

        # 1b. Prune orphaned skill files — a mode moved to a different pack (or removed
        # outright) otherwise leaves its old installed copy behind forever: the sync above
        # is additive-only and never revisits a path once written (mission-domain-consequence
        # finding, wo-pack-split-data round 1). Only prunes paths this installer itself wrote
        # in a PRIOR install (present in the manifest with a real write operation) that the
        # current canonical tree no longer produces — never a file it doesn't recognize.
        existing_manifest = read_manifest("claude_code", self.ds_home, self.config_root)
        if catalog_source is not None and existing_manifest is not None:
            skills_root = self.config_root / "skills"
            for entry in existing_manifest.get("files", []):
                path_str = entry.get("path", "")
                if not path_str or entry.get("operation") in ("skip", "delete"):
                    continue
                if path_str in skill_targets:
                    continue
                target_path = Path(path_str)
                if skills_root not in target_path.parents:
                    continue
                ops.append(
                    FileOp(
                        target=target_path,
                        op="delete",
                        backup_required=True,
                        source_hash="",
                        reason=(
                            "Remove orphaned skill file no longer produced by canonical "
                            "(pack reorganized or mode removed)"
                        ),
                        safety_notes=(
                            "This installer wrote this file in a prior install (recorded in "
                            "the manifest); canonical no longer produces it. Backed up before "
                            "removal."
                        ),
                        backup_path=backup_base,
                    )
                )

        # 2. CLAUDE.md — spliced between the AUTO-ROUTING markers, never truncated.
        #
        # WO-CLAUDEMD-CLOBBER. This was op="create" carrying the whole generated file,
        # and the apply loop atomic_writes anything with source_content — so
        # ~/.claude/CLAUDE.md, the operator's GLOBAL personal instruction file for every
        # project, was a full overwrite target with no protected region. Operator report:
        # "when it builds it rewrites all of claude.md."
        #
        # merge_claude_md is the contract that already existed in generate_routing and
        # was bypassed here. Merging at PLAN time is the settings.json precedent
        # (merge_settings, a few lines below): the apply loop still writes a whole
        # document, it is simply the right document now.
        claude_md_content = pack["files"].get("CLAUDE.md")
        if claude_md_content is not None:
            claude_target = self.config_root / "CLAUDE.md"
            existing_claude_md = (
                claude_target.read_text(encoding="utf-8") if claude_target.is_file() else None
            )
            merged_claude_md, disposition, detail = merge_claude_md(
                existing_claude_md, claude_md_content
            )
            if disposition == CLAUDE_MD_REFUSED:
                # A hand-written instruction file is not a projection. Skip it and say
                # so — an install that quietly destroys the operator's own notes is
                # worse than an install that reports one file it would not touch.
                ops.append(
                    FileOp(
                        target=claude_target,
                        op="skip",
                        backup_required=False,
                        source_hash=compute_hash(claude_md_content),
                        source_content=None,
                        reason=f"CLAUDE.md {detail}",
                        safety_notes=(
                            "Hand-written content is never overwritten. Nothing was written "
                            "to this file."
                        ),
                    )
                )
            else:
                ops.append(
                    FileOp(
                        target=claude_target,
                        op="create",
                        backup_required=claude_target.exists(),
                        source_hash=compute_hash(merged_claude_md or ""),
                        source_content=merged_claude_md,
                        reason=f"CLAUDE.md {detail}",
                        safety_notes=(
                            "Only the region between the AUTO-ROUTING markers is replaced; "
                            "every byte outside it is preserved. The prior file is backed up "
                            f"to {backup_base} before the write."
                            if disposition != "created"
                            else "No existing CLAUDE.md; the projection was written whole."
                        ),
                        backup_path=backup_base if claude_target.exists() else None,
                    )
                )

        # 2b. AGENTS.md — create (routing table target of CLAUDE.md's @AGENTS.md
        # import; without it the installed routing surface has no trigger keywords)
        agents_md_content = pack["files"].get("AGENTS.md")
        if agents_md_content:
            agents_target = self.config_root / "AGENTS.md"
            ops.append(
                FileOp(
                    target=agents_target,
                    op="create",
                    backup_required=agents_target.exists(),
                    source_hash=compute_hash(agents_md_content),
                    source_content=agents_md_content,
                    reason="Install generated AGENTS.md (resolves CLAUDE.md @AGENTS.md import)",
                    safety_notes=(
                        "Generated projection — overwritten on every install. "
                        "Existing file is backed up before write."
                    ),
                    backup_path=backup_base if agents_target.exists() else None,
                )
            )

        # 3. settings.json — merge_json (with {hooks_dir} interpolation + legacy purge)
        hooks_dir = self.config_root / "hooks"
        if self.hook_mode == "module":
            interpolated_hooks = _interpolate_hook_modules(pack["settings_hooks"], _python_cmd())
        else:
            interpolated_hooks = _interpolate_hooks_dir(pack["settings_hooks"], hooks_dir)
        settings_target = self.config_root / "settings.json"
        existing_settings = load_settings(settings_target)
        # Every Dream Studio hook this install does not register goes, in either mode: a
        # previous install's copied-file commands, another app interpreter's module
        # commands, or (files mode) an app's module commands, so nothing runs twice.
        # Ownership is the exact shape is_ds_hook_command() accepts, never a substring.
        existing_settings, _superseded = purge_superseded_ds_hooks(
            existing_settings,
            {h.get("command", "") for e in interpolated_hooks for h in e.get("hooks", [])},
            hooks_dir,
        )
        merged, skip_reasons = merge_settings(existing_settings, interpolated_hooks)
        merged, _purged = purge_legacy_hooks(merged)
        merged = dedup_hooks_by_normalized_command(merged, hooks_dir)
        merged = purge_read_posttooluse_matcher(merged)
        if self.scope == "project":
            # Project-scope settings must not register hook events — the user-global
            # ~/.claude/settings.json is the single dispatch surface.  Registering hooks
            # in both settings files causes every event to fire twice.
            merged = purge_all_hook_registrations(merged)
        # NO STATUS LINE. It ran a separate Python process on every render and
        # shelled out to git four times per run (rev-parse, branch, status
        # --porcelain, remote get-url) -- measured at 159 ms x ~30 renders, about
        # 4.8 seconds per turn, the single most expensive thing in the platform.
        # Removed at the operator's instruction rather than optimised: a status
        # bar is not worth a per-render subprocess budget.
        merged.pop("statusLine", None)
        merged_content = settings_to_json(merged)
        reason = (
            "Remove hook registrations from project-scope settings (single dispatch surface: user-global)"
            if self.scope == "project"
            else "Append DS spool emitter hooks (UserPromptSubmit, Stop, PostCompact, PostToolUse)"
        )
        ops.append(
            FileOp(
                target=settings_target,
                op="merge_json",
                backup_required=True,
                source_hash=compute_hash(merged_content),
                source_content=merged_content,
                reason=reason,
                safety_notes=(
                    "Additive only — never removes existing hooks. " f"Skipped: {skip_reasons}"
                    if skip_reasons
                    else "Additive only."
                ),
                backup_path=backup_base,
            )
        )

        # 4. settings.local.json — always skip
        local_target = self.config_root / "settings.local.json"
        ops.append(
            FileOp(
                target=local_target,
                op="skip",
                backup_required=False,
                source_hash="",
                reason="private/local config — never touched by DS installer",
                safety_notes="settings.local.json is operator-local and excluded from all DS operations.",
            )
        )

        # 5. Agent profiles — install canonical/agents/**/*.md to config_root/agents/
        agents_src_dir = canonical_root / "agents"
        if catalog_source is not None and agents_src_dir.is_dir():
            for agent_file in sorted(agents_src_dir.rglob("*.md")):
                if agent_file.name == "README.md":
                    continue
                # --agents narrows the round table's OWN reviewers only (the
                # `review-` prefix) -- Dream Studio's ~45 domain specialists are a
                # different thing this flag has never covered, so they always
                # install regardless of the subset.
                if (
                    self._allowed_reviewer_names is not None
                    and agent_file.name.startswith(PREFIX)
                    and agent_file.name not in self._allowed_reviewer_names
                ):
                    continue
                content = agent_file.read_text(encoding="utf-8")
                if agent_file.name.startswith(PREFIX):
                    # A pinned seat (core.config.seat_providers) routes to a
                    # different provider -- see SpecialistAgentsInstaller's own
                    # "skipped"/model_alias_override for the identical reasoning,
                    # applied here to Claude Code's own native install path.
                    seat = seat_name_for_file(agent_file, repo_root=self.git_repo_root)
                    provider, model_override, _effort_override = resolve_seat_assignment(
                        seat, "claude_code"
                    )
                    if provider != "claude_code" and self._allowed_reviewer_names is None:
                        continue
                    if model_override is not None:
                        content = set_model_alias(content, model_override)
                rel = agent_file.relative_to(agents_src_dir)
                target = self.config_root / "agents" / rel
                ops.append(
                    FileOp(
                        target=target,
                        op="create",
                        backup_required=target.exists(),
                        source_hash=compute_hash(content),
                        source_content=content,
                        reason=f"Install {agent_file.stem} agent profile for Claude Code",
                        safety_notes="Creates parent directories as needed.",
                        backup_path=backup_base if target.exists() else None,
                    )
                )

        # 5b. A project's own round-table seats — the same target directory as step 5's
        # canonical bench, sourced from git_repo_root's `.ds-review-lanes.yml` instead
        # of canonical/agents/. Empty (and a no-op) whenever git_repo_root is unset or
        # has no marker; see `integrations.compiler.reviewers.project_reviewer_files`.
        if self.git_repo_root is not None:
            for project_file in project_reviewer_files(self.git_repo_root):
                if (
                    self._allowed_reviewer_names is not None
                    and project_file.name not in self._allowed_reviewer_names
                ):
                    continue
                seat = seat_name_for_file(project_file, repo_root=self.git_repo_root)
                provider, model_override, _effort_override = resolve_seat_assignment(
                    seat, "claude_code"
                )
                if provider != "claude_code" and self._allowed_reviewer_names is None:
                    continue
                content = project_file.read_text(encoding="utf-8")
                if model_override is not None:
                    content = set_model_alias(content, model_override)
                target = self.config_root / "agents" / project_file.name
                ops.append(
                    FileOp(
                        target=target,
                        op="create",
                        backup_required=target.exists(),
                        source_hash=compute_hash(content),
                        source_content=content,
                        reason=f"Install {project_file.stem} project reviewer for Claude Code",
                        safety_notes="Creates parent directories as needed.",
                        backup_path=backup_base if target.exists() else None,
                    )
                )

        # 6a. NO WORKFLOW PROJECTION. canonical/workflows/ is the source AND the only
        # reader: control.execution.workflow.registry resolves _DEFAULT_DIR to it, and
        # core.gates.pre_push reads canonical/workflows/pre-push.yaml directly. Nothing
        # in the codebase has ever read the installed copy.
        #
        # So this step wrote 24 YAMLs (~230 KB) that were never opened -- and then the
        # copy went stale against canonical, which is the drift the CHANGELOG records as
        # having shipped a bug: two gates present in one file, missing from the other.
        # A second copy that nobody reads cannot be useful and can only be wrong.
        #
        # Removed rather than guarded: a drift check on a file with no reader is just a
        # more expensive way to keep a redundant copy.

        # 6b. Workflow contract — copy docs/contracts/workflow-contract.md into ds-workflow skill
        source_root = self._get_source_root()
        contract_src = source_root / "docs" / "contracts" / "workflow-contract.md"
        if catalog_source is not None and contract_src.is_file():
            content = contract_src.read_text(encoding="utf-8")
            contract_target = (
                self.config_root
                / "skills"
                / "ds-workflow"
                / "docs"
                / "contracts"
                / "workflow-contract.md"
            )
            ops.append(
                FileOp(
                    target=contract_target,
                    op="create",
                    backup_required=contract_target.exists(),
                    source_hash=compute_hash(content),
                    source_content=content,
                    reason="Install workflow contract into ds-workflow skill for schema validation",
                    safety_notes="Referenced by ds-workflow SKILL.md for runner validation.",
                    backup_path=backup_base if contract_target.exists() else None,
                )
            )

        # 7. Hook files — copy hook scripts, meta handlers, and .plugin-root sidecar
        source_root = self._get_source_root()
        if self.hook_mode == "files":
            ops.extend(_collect_hook_file_ops(source_root, hooks_dir, source_root, backup_base))
        else:
            # Module mode copies nothing. A previous files-mode install's copies -- the
            # handler tree, its __init__ shims and the .plugin-root/.ds-source-root sidecars
            # that put the checkout on sys.path -- are removed, but only the ones this
            # root's manifest records this installer writing.
            ops.extend(self._stale_hook_copy_ops(existing_manifest, hooks_dir, backup_base))

        # 7b. Git pre-push hook — install to <git_repo_root>/.git/hooks/pre-push (B.3).
        # Opt-in: only when git_repo_root is explicitly provided. The CLI sets this
        # to cwd when running `ds integrate install`; tests leave it None so the
        # operator's real .git/hooks/ is never touched.
        # Skipped when skip_hook_install=True (set via config.json skip_hook_install key).
        git_hook_src = source_root / "hooks" / "git" / "pre-push"
        git_hooks_dir = (self.git_repo_root / ".git" / "hooks") if self.git_repo_root else None
        if (
            not self.skip_hook_install
            and git_hook_src.is_file()
            and git_hooks_dir is not None
            and git_hooks_dir.is_dir()
        ):
            hook_content = git_hook_src.read_text(encoding="utf-8")
            git_hook_target = git_hooks_dir / "pre-push"
            ops.append(
                FileOp(
                    target=git_hook_target,
                    op="create",
                    backup_required=git_hook_target.exists(),
                    source_hash=compute_hash(hook_content),
                    source_content=hook_content,
                    reason="Install Dream Studio pre-push gate (B.3)",
                    safety_notes=(
                        "Runs canonical/workflows/pre-push.yaml gates before every push. "
                        "Bypass in emergencies with `git push --no-verify`. "
                        "Existing pre-push hook is backed up before overwrite."
                    ),
                    backup_path=backup_base if git_hook_target.exists() else None,
                )
            )

        # 8. installed-version: write version marker (must be last). Module mode runs from
        # an installed app, whose installed-version (`<version> <sha>`) is written by
        # `ds self-install`; rewriting it here with the bare VERSION would lose the sha.
        source_root = self._get_source_root()
        version_file = source_root / "VERSION"
        if self.hook_mode == "files" and version_file.is_file():
            repo_version = version_file.read_text(encoding="utf-8").strip()
            version_target = ds_home / "state" / "installed-version"
            ops.append(
                FileOp(
                    target=version_target,
                    op="create",
                    backup_required=False,
                    source_hash=compute_hash(repo_version + "\n"),
                    source_content=repo_version + "\n",
                    reason="Write installed-version marker after successful install",
                    safety_notes="Tracks which source version is currently installed in this home.",
                )
            )

        # A path this plan writes is never also deleted by it. The skill sweep removes
        # files a skill directory does not ship, and the workflow contract is installed
        # into one: deleted first and then (manifest says "unchanged") not written, it
        # vanished on every second install.
        written = {str(op.target) for op in ops if op.op not in ("delete", "skip", "keep")}
        ops = [op for op in ops if not (op.op == "delete" and str(op.target) in written)]
        return FileOpPlan(ops=ops, tool="claude_code", scope=self.scope)

    def _stale_hook_copy_ops(
        self, manifest: dict[str, Any] | None, hooks_dir: Path, backup_base: Path
    ) -> list[FileOp]:
        """Retire the hook files a previous files-mode install copied under *hooks_dir*.

        RETIRED, NOT DELETED. A Claude Code session that started before this install
        keeps running the old commands -- `python <hooks>/dispatch/hooks.py Stop` -- until
        it restarts, and deleting those files under it made every such hook exit non-zero,
        which blocks Edit/Write, prompts and Stop. So each registered entry script becomes
        a stub: run.py and dispatch/hooks.py exit 0 and ask for a restart; the two
        enforcement entry points hand the call to the installed module, so enforcement
        stays on in those sessions. The rest of the copied tree is kept (recorded).

        No later install deletes any of it, because no install can know that every
        session from before the first one has ended. Only an explicit purge
        (`ds integrate install ... --purge-retired-hooks`) removes everything recorded.
        """
        if manifest is None:
            return []
        recorded: list[Path] = []
        for entry in manifest.get("files", []):
            path_str = entry.get("path", "")
            if not path_str or entry.get("operation") in ("skip", "delete"):
                continue
            target = Path(path_str)
            if hooks_dir in target.parents and target not in recorded:
                recorded.append(target)
        if not recorded:
            return []

        def _rel(p: Path) -> str:
            return p.relative_to(hooks_dir).as_posix()

        entries = [p for p in recorded if _rel(p) in DS_HOOK_FILES]
        ops: list[FileOp] = []
        for target in recorded:
            if self.purge_retired_hooks:
                ops.append(
                    FileOp(
                        target=target,
                        op="delete",
                        backup_required=True,
                        source_hash="",
                        reason="Remove a retired hook file: hooks run from the installed app",
                        safety_notes=(
                            "Recorded in this config root's manifest; its command was "
                            "replaced by the previous install. Backed up before removal."
                        ),
                        backup_path=backup_base,
                    )
                )
            elif target in entries:
                stub = _retired_stub_for(_rel(target))
                current = target.read_text(encoding="utf-8") if target.is_file() else None
                if current == stub:
                    ops.append(
                        FileOp(
                            target=target,
                            op="keep",
                            backup_required=False,
                            source_hash="",
                            reason="Keep a retired hook entry point",
                            safety_notes="Already the current stub; untouched.",
                        )
                    )
                elif target.is_file():
                    ops.append(
                        FileOp(
                            target=target,
                            op="create",
                            backup_required=True,
                            source_hash=compute_hash(stub),
                            source_content=stub,
                            reason=(
                                "Retire a copied hook entry point: hand enforcement to the "
                                "installed module, or exit 0 and ask for a restart"
                            ),
                            safety_notes=(
                                "A running session still calls this file until it restarts; "
                                "only --purge-retired-hooks removes it."
                            ),
                            backup_path=backup_base,
                        )
                    )
            else:
                ops.append(
                    FileOp(
                        target=target,
                        op="keep",
                        backup_required=False,
                        source_hash="",
                        reason="Keep a copied hook file until --purge-retired-hooks removes it",
                        safety_notes="Untouched in this run.",
                    )
                )
        return ops

    def backup_root(self, ds_home: Path) -> Path:
        """This config root's own backup directory: <home>/backups/claude_code/<root key>,
        the key its manifest is filed under. One shared directory let two roots' backups
        of the same relative path overwrite each other."""
        from integrations.manifest import config_root_key

        return ds_home / "backups" / "claude_code" / config_root_key(self.config_root)

    def _refuse_writes_outside_the_root(self, file_plan: Any) -> None:
        """Every planned write lands in this root, the Dream Studio home, or (only when
        one was given) the named repository's .git/hooks -- nothing else.

        An install is for ONE Claude Code root. A planned write anywhere else means the
        root was resolved one way and a path another (the class of bug that once wrote a
        profile's root while the environment named a different one), so the whole
        install is refused before anything is written.
        """
        allowed = [self.config_root.resolve(), get_ds_home(self.ds_home).resolve()]
        if self.git_repo_root is not None:
            allowed.append((self.git_repo_root / ".git" / "hooks").resolve())
        outside = sorted(
            str(op.target)
            for op in file_plan.ops
            if op.op != "skip"
            and not any(
                root == Path(op.target).resolve() or root in Path(op.target).resolve().parents
                for root in allowed
            )
        )
        if outside:
            raise RefusalError(
                f"refusing to install into {self.config_root}: the plan writes outside it "
                f"and the Dream Studio home: {outside[:5]}"
            )

    def install(self, mode: Literal["dry_run", "execute"]) -> dict[str, Any]:
        if mode not in ("dry_run", "execute"):
            raise RefusalError(
                f"install() requires mode='dry_run' or mode='execute'; got {mode!r}. "
                "Use --dry-run to simulate or --execute to write files."
            )

        file_plan = self.plan()
        plan_summary = file_plan.summary()
        self._refuse_writes_outside_the_root(file_plan)

        if mode == "dry_run":
            changes = [op for op in file_plan.ops if will_change(op)]
            return {
                "mode": "dry_run",
                "tool": "claude_code",
                "scope": self.scope,
                "config_root": str(self.config_root),
                "files_written": [],
                "plan": plan_summary,
                # What an --execute would actually change, by the executor's comparison;
                # "plan" lists every file the install manages, changed or not.
                "changes": FileOpPlan(ops=changes, tool="claude_code", scope=self.scope).summary(),
                "unchanged_count": len(file_plan.ops) - len(changes),
                "ok": True,
            }

        # execute mode
        ds_home = get_ds_home(self.ds_home)
        backup_dir = self.backup_root(ds_home)
        files_written: list[dict[str, Any]] = []
        manifest_files: list[dict[str, Any]] = []
        agents_installed: list[str] = []
        hooks_installed: list[str] = []

        # Load existing manifest for incremental hash comparison
        existing_manifest = read_manifest("claude_code", self.ds_home, self.config_root)
        manifest_hash_map: dict[str, str] = {}
        if existing_manifest:
            for entry in existing_manifest.get("files", []):
                p, h = entry.get("path", ""), entry.get("content_hash", "")
                if h and entry.get("operation") not in ("skip",):
                    manifest_hash_map[p] = h

        # Per-category install counters
        skills_packs: set[str] = set()
        skills_files_copied = 0
        skills_files_updated = 0
        skills_files_unchanged = 0
        skills_files_removed = 0
        workflows_copied = 0
        workflows_updated = 0
        workflows_unchanged = 0
        hook_files_installed: list[str] = []
        hook_files_removed = 0

        for op in file_plan.ops:
            if op.op == "skip":
                continue

            if op.op == "keep":
                # Not written, but still ours: the next install must find it to remove it.
                manifest_files.append(
                    {"path": str(op.target), "operation": "keep", "content_hash": ""}
                )
                continue

            if op.op == "delete":
                backup_path: Path | None = None
                if op.target.exists():
                    if op.backup_required:
                        backup_path = backup_before_write(
                            op.target, backup_dir, relative_to=self.config_root
                        )
                    op.target.unlink()
                    hooks_root = self.config_root / "hooks"
                    if hooks_root in op.target.parents:
                        _prune_empty_ancestors(op.target.parent, stop_at=hooks_root)
                        hook_files_removed += 1
                    else:
                        _prune_empty_ancestors(
                            op.target.parent, stop_at=self.config_root / "skills"
                        )
                        skills_files_removed += 1
                files_written.append(
                    {
                        "path": str(op.target),
                        "op": "delete",
                        "backup_path": str(backup_path) if backup_path else None,
                    }
                )
                continue

            target_str = str(op.target)
            # Unchanged means the file on disk already holds this content -- not that the
            # manifest recorded it once. After `ds uninstall` the recorded hash still
            # matched and the reinstall wrote nothing back.
            is_unchanged = already_on_disk(op)

            # Categorize op
            parts = list(Path(op.target).parts)
            in_skills = "skills" in parts
            in_workflows = "workflows" in parts and not in_skills
            in_agents = "agents" in parts
            in_hooks = "hooks" in parts and not in_skills

            if in_skills:
                skill_idx = parts.index("skills")
                if skill_idx + 1 < len(parts):
                    skills_packs.add(parts[skill_idx + 1])
                if is_unchanged:
                    skills_files_unchanged += 1
                elif op.target.exists():
                    skills_files_updated += 1
                else:
                    skills_files_copied += 1
            elif in_workflows:
                if is_unchanged:
                    workflows_unchanged += 1
                elif op.target.exists():
                    workflows_updated += 1
                else:
                    workflows_copied += 1
            elif in_agents:
                agents_installed.append(Path(op.target).stem)
            elif in_hooks:
                hook_files_installed.append(Path(op.target).name)
            elif Path(op.target).name == "settings.json":
                hooks_installed.append("settings.json")

            if is_unchanged:
                manifest_files.append(
                    {
                        "path": target_str,
                        "operation": "unchanged",
                        "content_hash": op.source_hash,
                        "backup_path": None,
                    }
                )
                continue

            backup_path: Path | None = None
            if op.backup_required and op.target.exists():
                backup_path = backup_before_write(
                    op.target, backup_dir, relative_to=self.config_root
                )

            if op.source_content is not None:
                # A merge into a file the operator owns (CLAUDE.md, settings.json) keeps that
                # file's own newline; everything the installer projects is written as LF.
                owned = op.op == "merge_json" or op.target == self.config_root / "CLAUDE.md"
                keep = file_newline(op.target) if owned else None
                atomic_write(op.target, op.source_content, newline=keep or "\n")
            elif op.source_path is not None:
                atomic_copy(op.source_path, op.target)

            files_written.append(
                {
                    "path": target_str,
                    "op": op.op,
                    "backup_path": str(backup_path) if backup_path else None,
                }
            )
            manifest_files.append(
                {
                    "path": target_str,
                    "operation": op.op,
                    "content_hash": op.source_hash,
                    "backup_path": str(backup_path) if backup_path else None,
                }
            )

        manifest = build_manifest(
            tool="claude_code",
            scope=self.scope,
            ds_version=_get_ds_version(),
            files=manifest_files,
            config_root=self.config_root,
        )
        write_manifest("claude_code", manifest, self.ds_home, self.config_root)

        # B.3: ensure the git pre-push hook is executable on Unix-like systems.
        # FileOp's atomic_write does not preserve the +x bit and Windows ignores it.
        git_hook_installed = False
        if self.skip_hook_install:
            print(
                "\nPre-push hook installation skipped"
                " (config: skip_hook_install=true).\n"
                "To install it, remove skip_hook_install from config.json"
                " and re-run ds integrate install."
            )
        elif self.git_repo_root is not None:
            git_hook_path = self.git_repo_root / ".git" / "hooks" / "pre-push"
            if git_hook_path.is_file():
                if platform.system() != "Windows":
                    try:
                        git_hook_path.chmod(
                            git_hook_path.stat().st_mode
                            | stat.S_IEXEC
                            | stat.S_IXGRP
                            | stat.S_IXOTH
                        )
                    except OSError:
                        pass
                git_hook_installed = True
                print(
                    "\nPre-push hook installed to .git/hooks/pre-push\n"
                    "  Checks: formatting (black), lint baseline, skill-sync,"
                    " eval suite, atlas-leak, docs-drift\n"
                    "  To bypass once:    git push --no-verify\n"
                    "  To disable always: set skip_hook_install=true in"
                    " ~/.dream-studio/config.json, then re-run ds integrate install\n"
                    "  Docs: docs/contributing/pre-push-hook.md"
                )

        # Post-install validation (inline lightweight check)
        validation = _post_install_validate(self.config_root, self.config_root / "settings.json")

        # Write global launcher scripts. Module mode runs from an installed app, whose one
        # launcher (<home>/bin/ds.cmd) `ds self-install` owns; this one would point it back
        # at a checkout and append a PATH line to the shell profile.
        if self.hook_mode == "files":
            launcher_output = _write_global_launcher(ds_home=ds_home)
            print(launcher_output["path_instructions"])
        else:
            launcher_output = {"skipped": "module mode: ds self-install owns the launcher"}

        # Print first-run guide if no active projects exist
        first_run_guide = _first_run_guide(ds_home=ds_home)
        if first_run_guide:
            print(first_run_guide)

        # Print harvest pointer
        print(
            "\nOptional: Personalize Dream Studio from your session history.\n"
            "Run: ds memory ingest-sessions\n"
            "(You will be asked for consent before anything is stored.)"
        )

        return {
            "mode": "execute",
            "tool": "claude_code",
            "scope": self.scope,
            "config_root": str(self.config_root),
            "files_written": files_written,
            "skills": {
                "packs_synced": len(skills_packs),
                "files_copied": skills_files_copied,
                "files_updated": skills_files_updated,
                "files_unchanged": skills_files_unchanged,
                "files_removed": skills_files_removed,
            },
            "workflows": {
                "copied": workflows_copied,
                "updated": workflows_updated,
                "unchanged": workflows_unchanged,
            },
            "agents_installed": agents_installed,
            "hooks_installed": hooks_installed,
            "hook_files_installed": hook_files_installed,
            "hook_files_removed": hook_files_removed,
            "hook_mode": self.hook_mode,
            "git_hook_installed": git_hook_installed,
            "launcher": launcher_output,
            "plan": plan_summary,
            "validation": validation,
            "ok": True,
        }
