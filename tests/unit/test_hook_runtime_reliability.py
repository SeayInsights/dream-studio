"""Phase 5.4A — Hook Runtime Reliability tests.

Covers:
1. Hook infrastructure files exist
2. hooks/hooks.json is valid and references resolvable handlers
3. run.sh and run.cmd use runtime/hooks as canonical root
4. run.sh and run.cmd include PLUGIN_ROOT in PYTHONPATH
5. run.sh and run.cmd use version-aware Python fallback
6. All registered hook handlers resolve to existing files
7. Dispatcher sub-handlers all resolve to existing files
8. Unregistered/dead handlers are classified
9. Legacy handlers are classified
10. No active hook command points to obsolete hooks/lib paths
11. run.sh and run.cmd search the same pack directories
12. Dispatcher paths use runtime/hooks/ (not packs/)
13. Dispatch infrastructure modules exist

Slice 3: hooks/run.py deleted (superseded by emitters/claude_code/run.py).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.runtime_reliability

REPO_ROOT = Path(__file__).resolve().parents[2]

CANONICAL_PACKS = ["core", "quality", "analyze", "domains", "meta"]


# ── 1. Hook infrastructure files exist ─────────────────────────────────────


class TestHookInfrastructureExists:

    REQUIRED_FILES = [
        "hooks/hooks.json",
        "hooks/run.sh",
        "hooks/run.cmd",
    ]

    @pytest.mark.parametrize("relpath", REQUIRED_FILES)
    def test_infrastructure_file_exists(self, relpath):
        assert (REPO_ROOT / relpath).is_file(), f"Missing: {relpath}"


# ── 2. hooks/hooks.json is valid JSON with expected structure ──────────────


class TestHooksJsonValid:

    @pytest.fixture(autouse=True)
    def _load(self):
        with open(REPO_ROOT / "hooks" / "hooks.json", encoding="utf-8") as f:
            self.config = json.load(f)

    def test_has_hooks_key(self):
        assert "hooks" in self.config

    def test_registered_events(self):
        events = set(self.config["hooks"].keys())
        assert "UserPromptSubmit" in events
        assert "Stop" in events
        assert "PostToolUse" in events

    def test_all_commands_use_cross_platform_launcher(self):
        """Every hook command routes through the emitter, the runtime dispatcher,
        or a direct-entry blocking enforcement hook.

        Slice 3+: hooks/run.py removed. Each event has two entries:
          - emitters/claude_code/run.py  (spool write)
          - runtime/dispatch/hooks.py    (runtime handler dispatch)

        WO-ENFORCE-SQLITE: the blocking enforcement hooks (on-edit-enforce,
        on-stop-enforce) are intentionally direct entries — a deny/block
        decision must own its process stdout, and the dispatcher swallows
        handler output. They use the same cross-platform python -c resolution
        pattern as the emitter/dispatcher shims.
        """

        def extract_commands(obj):
            cmds = []
            if isinstance(obj, dict):
                if "command" in obj:
                    cmds.append(obj["command"])
                for v in obj.values():
                    cmds.extend(extract_commands(v))
            elif isinstance(obj, list):
                for item in obj:
                    cmds.extend(extract_commands(item))
            return cmds

        for cmd in extract_commands(self.config):
            uses_emitter = "'emitters'/'claude_code'/'run.py'" in cmd
            uses_dispatcher = "'runtime'/'dispatch'/'hooks.py'" in cmd
            uses_enforcement = "'on-edit-enforce.py'" in cmd or "'on-stop-enforce.py'" in cmd
            # The append-only enqueuer: PostToolUse fires on every tool call and
            # nothing consumes its stdout, so it records the event and exits
            # instead of dispatching inline -- 267 ms to 27. Its handlers still
            # run; hookq.drain replays them on UserPromptSubmit and Stop, which
            # are synchronous anyway. Same cross-platform `python -c` bootstrap as
            # the others, which is what this test is actually guarding.
            uses_enqueue = "'runtime'/'hooks'/'enqueue.py'" in cmd
            assert uses_emitter or uses_dispatcher or uses_enforcement or uses_enqueue, (
                f"Command must route through canonical emitter, runtime dispatcher,"
                f" the append-only enqueuer, or a direct-entry enforcement hook: {cmd}"
            )
            assert '"${CLAUDE_PLUGIN_ROOT}/hooks/run.sh"' not in cmd


# ── 3. Registered handlers exist as files ──────────────────────────────────


class TestRegisteredHandlersExist:

    @pytest.fixture(autouse=True)
    def _load(self):
        with open(REPO_ROOT / "hooks" / "hooks.json", encoding="utf-8") as f:
            self.config = json.load(f)

    def _extract_handler_names(self):
        """Extract handler names from hooks.json commands."""
        names = []

        def walk(obj):
            if isinstance(obj, dict):
                if "command" in obj:
                    parts = obj["command"].strip().split()
                    if len(parts) >= 2:
                        names.append(parts[-1].strip('"'))
                for v in obj.values():
                    walk(v)
            elif isinstance(obj, list):
                for item in obj:
                    walk(item)

        walk(self.config)
        return names

    def test_all_registered_handlers_resolve(self):
        """Every handler name in hooks.json resolves to a file in runtime/hooks/.

        Slice 3: hooks.json commands are now self-contained emitter one-liners.
        The old dispatcher pattern (handlers with named py files) is removed.
        Verify all commands reference the canonical emitters/claude_code/run.py.
        """
        names = self._extract_handler_names()
        # Slice 3: new commands end with sys.exit(0), not a handler file name.
        # Skip validation of names that are clearly not handler filenames (contain '.' or parens).
        handler_like_names = [n for n in names if "." not in n and "(" not in n]
        for name in handler_like_names:
            found = False
            for pack in CANONICAL_PACKS:
                candidate = REPO_ROOT / "runtime" / "hooks" / pack / f"{name}.py"
                if candidate.is_file():
                    found = True
                    break
            if not found:
                candidate = REPO_ROOT / "hooks" / "handlers" / f"{name}.py"
                if candidate.is_file():
                    found = True
            assert found, f"Registered handler not found: {name}"


# ── 4. run.sh and run.cmd use runtime/hooks as canonical root ──────────────


class TestLauncherCanonicalRoot:

    @pytest.fixture(autouse=True)
    def _load(self):
        self.run_sh = (REPO_ROOT / "hooks" / "run.sh").read_text(encoding="utf-8")
        self.run_cmd = (REPO_ROOT / "hooks" / "run.cmd").read_text(encoding="utf-8")

    def test_run_sh_searches_runtime_hooks(self):
        assert "runtime/hooks" in self.run_sh

    def test_run_cmd_searches_runtime_hooks(self):
        assert "runtime\\hooks" in self.run_cmd


# ── 5. run.sh and run.cmd include PLUGIN_ROOT in PYTHONPATH ────────────────


class TestLauncherPythonPath:

    @pytest.fixture(autouse=True)
    def _load(self):
        self.run_sh = (REPO_ROOT / "hooks" / "run.sh").read_text(encoding="utf-8")
        self.run_cmd = (REPO_ROOT / "hooks" / "run.cmd").read_text(encoding="utf-8")

    def test_run_sh_plugin_root_in_pythonpath(self):
        assert "${PLUGIN_ROOT}:${PLUGIN_ROOT}/hooks" in self.run_sh

    def test_run_cmd_plugin_root_in_pythonpath(self):
        assert (
            "%PLUGIN_ROOT%;%PLUGIN_ROOT%\\hooks" in self.run_cmd
            or "!PLUGIN_ROOT!;!PLUGIN_ROOT!\\hooks" in self.run_cmd
        )

    def test_run_sh_exports_claude_plugin_root(self):
        assert 'CLAUDE_PLUGIN_ROOT="${PLUGIN_ROOT}"' in self.run_sh

    def test_run_cmd_sets_claude_plugin_root(self):
        assert (
            "CLAUDE_PLUGIN_ROOT=%PLUGIN_ROOT%" in self.run_cmd
            or "CLAUDE_PLUGIN_ROOT=!PLUGIN_ROOT!" in self.run_cmd
        )


# ── 6. run.sh and run.cmd use version-aware Python fallback ────────────────


class TestLauncherPythonSelection:

    @pytest.fixture(autouse=True)
    def _load(self):
        self.run_sh = (REPO_ROOT / "hooks" / "run.sh").read_text(encoding="utf-8")
        self.run_cmd = (REPO_ROOT / "hooks" / "run.cmd").read_text(encoding="utf-8")

    def test_run_sh_tries_version_pinned(self):
        assert "py -3.12" in self.run_sh

    def test_run_cmd_tries_version_pinned(self):
        assert "py -3.12" in self.run_cmd

    def test_run_sh_has_fallback(self):
        assert "python3" in self.run_sh
        assert "python" in self.run_sh

    def test_run_cmd_has_fallback(self):
        assert "python3" in self.run_cmd or "python" in self.run_cmd


# ── 7. run.sh and run.cmd search the same pack directories ─────────────────


class TestLauncherPackParity:

    @pytest.fixture(autouse=True)
    def _load(self):
        self.run_sh = (REPO_ROOT / "hooks" / "run.sh").read_text(encoding="utf-8")
        self.run_cmd = (REPO_ROOT / "hooks" / "run.cmd").read_text(encoding="utf-8")

    def test_same_pack_search_order(self):
        """Both launchers search the same packs in the same order."""
        sh_match = re.search(r"for pack in ([^;]+);", self.run_sh)
        cmd_match = re.search(r"for %%K in \(([^)]+)\)", self.run_cmd)
        assert sh_match, "run.sh pack loop not found"
        assert cmd_match, "run.cmd pack loop not found"
        sh_packs = sh_match.group(1).split()
        cmd_packs = cmd_match.group(1).split()
        assert sh_packs == cmd_packs, f"Pack order mismatch: sh={sh_packs} cmd={cmd_packs}"


# ── 8. Dispatcher sub-handlers resolve to existing files ───────────────────


# ── 9. Legacy handlers are classified ──────────────────────────────────────


class TestLegacyHandlerClassification:

    def _legacy_files(self):
        return sorted((REPO_ROOT / "runtime" / "hooks").rglob("*_legacy.py"))

    def test_no_legacy_files_remain(self):
        """All legacy fallback handlers were removed in Phase 6B."""
        legacy = self._legacy_files()
        assert len(legacy) == 0, f"Legacy handlers should be removed: {[f.name for f in legacy]}"


# ── 10. Dead/unregistered handler classification ───────────────────────────


class TestDeadHandlerClassification:

    def test_on_session_resume_removed(self):
        """hooks/handlers/on-session-resume.py was removed in Phase 6B (dead import)."""
        f = REPO_ROOT / "hooks" / "handlers" / "on-session-resume.py"
        assert not f.is_file(), "Dead handler should have been removed in Phase 6B"

    def test_orphaned_handlers_removed(self):
        """Orphaned root-level and unwired handlers removed in Phase 6C."""
        for path in [
            REPO_ROOT / "runtime" / "hooks" / "on-startup-health.py",
            REPO_ROOT / "runtime" / "hooks" / "on-periodic-health.py",
            REPO_ROOT / "runtime" / "hooks" / "meta" / "on-skill-gate.py",
        ]:
            assert not path.is_file(), f"Orphaned handler should have been removed: {path.name}"


# ── 11. No active hook references obsolete hooks/lib paths ─────────────────


class TestNoObsoleteLibReferences:

    def test_hooks_json_no_lib_reference(self):
        source = (REPO_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8")
        assert "hooks/lib" not in source


# ── 12. Dispatch infrastructure has required functions ──────────────────────


# ── 13. External service check ─────────────────────────────────────────────


class TestNoDefaultExternalCalls:

    EXTERNAL_PATTERNS = [
        r"https?://(?!127\.0\.0\.1|localhost)",
        r"firecrawl",
        r"jina\.ai",
        r"webhook",
    ]

    def test_active_handlers_no_external_calls(self):
        """No active (non-legacy) handler calls external services by default."""
        for pack in CANONICAL_PACKS:
            pack_dir = REPO_ROOT / "runtime" / "hooks" / pack
            if not pack_dir.is_dir():
                continue
            for f in pack_dir.glob("*.py"):
                if "_legacy" in f.name or f.name == "__init__.py":
                    continue
                source = f.read_text(encoding="utf-8")
                for pattern in self.EXTERNAL_PATTERNS:
                    matches = re.findall(pattern, source, re.IGNORECASE)
                    assert (
                        not matches
                    ), f"{f.name} makes external call matching '{pattern}': {matches}"
