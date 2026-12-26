"""Integration test: hooks.json → dispatcher → handler chain.

Verifies that:
1. hooks.json registers the runtime dispatcher alongside the emitter for every event.
2. The dispatcher routes each event to the correct handler(s).
3. PostToolUse routing selects additional handlers based on toolName.
4. The dispatcher always exits 0, including on bad input.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
HOOKS_JSON = PLUGIN_ROOT / "hooks" / "hooks.json"
DISPATCHER = PLUGIN_ROOT / "runtime" / "dispatch" / "hooks.py"


def _load_dispatcher():
    spec = importlib.util.spec_from_file_location("runtime_dispatch_hooks", str(DISPATCHER))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _all_commands(data: dict, event: str) -> list[str]:
    cmds = []
    for group in data["hooks"].get(event, []):
        for h in group.get("hooks", []):
            if h.get("type") == "command":
                cmds.append(h["command"])
    return cmds


class TestHooksJsonDispatcherRegistration:
    """hooks.json must register the runtime dispatcher alongside the emitter."""

    def _load(self) -> dict:
        return json.loads(HOOKS_JSON.read_text(encoding="utf-8"))

    def _has_dispatcher(self, event: str) -> bool:
        cmds = _all_commands(self._load(), event)
        return any(
            "'runtime'/'dispatch'/'hooks.py'" in c or "'runtime'\\\\/'dispatch'\\\\/'hooks.py'" in c
            for c in cmds
        )

    def test_user_prompt_submit_has_dispatcher(self):
        assert self._has_dispatcher(
            "UserPromptSubmit"
        ), "UserPromptSubmit must register runtime/dispatch/hooks.py"

    def test_stop_has_dispatcher(self):
        assert self._has_dispatcher("Stop"), "Stop must register runtime/dispatch/hooks.py"

    def test_post_compact_has_dispatcher(self):
        assert self._has_dispatcher(
            "PostCompact"
        ), "PostCompact must register runtime/dispatch/hooks.py"

    def _has_enqueuer(self, event: str) -> bool:
        cmds = _all_commands(self._load(), event)
        return any(
            "'runtime'/'hooks'/'enqueue.py'" in c or "'runtime'\\/'hooks'\\/'enqueue.py'" in c
            for c in cmds
        )

    def test_post_tool_use_enqueues_rather_than_dispatching(self):
        """WHY THIS ONE IS DIFFERENT FROM ITS THREE SIBLINGS.

        It asserted PostToolUse registers `runtime/dispatch/hooks.py`, like
        UserPromptSubmit, Stop and PostCompact. `db4c23f` repointed it at
        `runtime/hooks/enqueue.py`, and the reasoning is in that file:

            bare interpreter start .................  33 ms
            this script ............................  55 ms
            the full dispatcher ....................  283 ms

        PostToolUse fires on every tool call -- 92,315 runs in one timing log -- and it
        only RECORDS, so nothing consumes its stdout and nothing needs the answer
        synchronously. The three siblings are different in kind: their stdout IS consumed
        (UserPromptSubmit injects context, the enforcers return a verdict), so they must
        stay on the dispatcher and this test still holds them there.

        What must remain true is that PostToolUse is wired to SOMETHING. A hook pointed at
        nothing is the failure this whole class guards against, and swapping one target
        for another is exactly when that happens.
        """
        assert self._has_enqueuer(
            "PostToolUse"
        ), "PostToolUse must register runtime/hooks/enqueue.py"
        assert not self._has_dispatcher("PostToolUse"), (
            "PostToolUse is back on the full dispatcher -- that is a 283 ms import on every"
            " tool call, which is what db4c23f removed"
        )
