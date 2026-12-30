"""``ds doctor --fix`` retires Studio's hook groups itself; it no longer shells out to a command.

``ds integrate install`` used to do this. It no longer exists, so the fix has to be the doctor's
own: remove Studio's groups from the root it examined, leave every other group and key alone, and
write nothing when there was nothing to remove.
"""

from __future__ import annotations

import json

from core.health.doctor_checks import _check_dispatcher_hooks, retire_studio_hooks

_STUDIO_MANAGED = {
    "dream_studio_managed": True,
    "hooks": [{"type": "command", "command": "python emitter.py"}],
}
_STUDIO_DISPATCHER = {
    "hooks": [{"type": "command", "command": "python runtime/dispatch/hooks.py UserPromptSubmit"}]
}
_OTHER = {"hooks": [{"type": "command", "command": "other-tool --notify"}]}


def _write(root, data):
    (root / "settings.json").write_text(json.dumps(data), encoding="utf-8")


def test_only_studio_groups_are_removed_and_everything_else_is_kept(tmp_path):
    _write(
        tmp_path,
        {
            "model": "keep-me",
            "hooks": {
                "UserPromptSubmit": [_STUDIO_DISPATCHER, _OTHER],
                "Stop": [_STUDIO_MANAGED],
            },
        },
    )
    assert _check_dispatcher_hooks(tmp_path) is True

    assert retire_studio_hooks(tmp_path) == 2

    after = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert after["model"] == "keep-me"
    assert after["hooks"]["UserPromptSubmit"] == [_OTHER]
    assert after["hooks"]["Stop"] == []
    assert _check_dispatcher_hooks(tmp_path) is False


def test_nothing_to_remove_leaves_the_file_untouched(tmp_path):
    _write(tmp_path, {"hooks": {"Stop": [_OTHER]}})
    before = (tmp_path / "settings.json").read_bytes()

    assert retire_studio_hooks(tmp_path) == 0
    assert (tmp_path / "settings.json").read_bytes() == before


def test_a_missing_settings_file_is_zero_and_is_not_created(tmp_path):
    assert retire_studio_hooks(tmp_path) == 0
    assert not (tmp_path / "settings.json").exists()


# What the installer of release #879 wrote, with no ``dream_studio_managed`` flag, for four events.
_APP_PYTHON = "/opt/ds/app/venv/bin/python"
_EMITTER_COMMANDS = {
    "UserPromptSubmit": f"{_APP_PYTHON} -I -X utf8 -m emitters.claude_code.run UserPromptSubmit",
    "PostToolUse": f"{_APP_PYTHON} -I -X utf8 -m emitters.claude_code.run PostToolUse",
    "PostCompact": f"{_APP_PYTHON} -I -X utf8 -m emitters.claude_code.run PostCompact",
    "Stop": f"{_APP_PYTHON} -I -X utf8 -m emitters.claude_code.run Stop",
}


def test_a_hook_group_that_runs_the_deleted_emitter_module_is_retired(tmp_path):
    """``emitters/claude_code/run.py`` is deleted; a settings file that still runs it as a module
    prints ``No module named emitters.claude_code.run`` on every event. ``ds doctor --fix`` must
    retire those groups (the check that triggers the fix reads ``UserPromptSubmit``) and leave
    every other group alone. The Rust port is held to the same by ``doctor_parity``."""
    hooks = {
        event: [{"hooks": [{"type": "command", "command": command}]}, _OTHER]
        for event, command in _EMITTER_COMMANDS.items()
    }
    _write(tmp_path, {"model": "keep-me", "hooks": hooks})
    assert _check_dispatcher_hooks(tmp_path) is True

    assert retire_studio_hooks(tmp_path) == 4

    after = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert after["model"] == "keep-me"
    assert after["hooks"] == {event: [_OTHER] for event in _EMITTER_COMMANDS}
    assert _check_dispatcher_hooks(tmp_path) is False


def test_an_emitter_hook_that_runs_the_script_by_path_is_retired_too(tmp_path):
    path_form = {"hooks": [{"command": "python /x/emitters/claude_code/run.py Stop"}]}
    _write(tmp_path, {"hooks": {"Stop": [path_form, _OTHER]}})

    assert retire_studio_hooks(tmp_path) == 1

    after = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert after["hooks"]["Stop"] == [_OTHER]
