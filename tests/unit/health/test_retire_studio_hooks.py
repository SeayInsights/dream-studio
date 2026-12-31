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


# What a user writes that only MENTIONS a Studio module or script. None of it is Studio's, so
# ``ds doctor --fix`` must leave every one of these hooks, and the groups holding them, alone.
_USER_COMMANDS = (
    "echo 'see -m emitters.claude_code.run docs'",
    "python -m emitters.claude_code.runner",
    "python -m emitters.claude_code.run_all",
    "python -m emitters.claude_code.run.sub",
    "python -m emitters.claude_code.other",
    "python /srv/myemitters/claude_code/run.py",
    "echo -m runtime.dispatch.hooks",
    "python -m runtime.dispatch.hooks.extra",
    "python /x/hooks/dispatch/hooks.py.bak",
    "node /x/hooks/dispatch/hooks.py",
)


def test_a_user_hook_that_only_mentions_a_studio_module_is_kept(tmp_path):
    groups = [{"hooks": [{"type": "command", "command": c}]} for c in _USER_COMMANDS]
    _write(tmp_path, {"hooks": {"UserPromptSubmit": groups, "Stop": groups}})
    before = (tmp_path / "settings.json").read_bytes()

    assert _check_dispatcher_hooks(tmp_path) is False
    assert retire_studio_hooks(tmp_path) == 0

    assert (tmp_path / "settings.json").read_bytes() == before


def test_a_group_with_a_studio_hook_and_a_user_hook_loses_only_the_studio_hook(tmp_path):
    studio = {
        "type": "command",
        "command": f"{_APP_PYTHON} -I -X utf8 -m emitters.claude_code.run Stop",
    }
    mine = {"type": "command", "command": "python -m emitters.claude_code.runner"}
    group = {"matcher": "*", "hooks": [studio, mine, dict(studio)]}
    _write(tmp_path, {"hooks": {"Stop": [group, _OTHER]}})

    assert retire_studio_hooks(tmp_path) == 1

    after = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert after["hooks"]["Stop"] == [{"matcher": "*", "hooks": [mine]}, _OTHER]
    assert list(after["hooks"]["Stop"][0]) == ["matcher", "hooks"]
    assert retire_studio_hooks(tmp_path) == 0


def test_a_group_of_only_studio_hooks_is_retired_whole(tmp_path):
    studio = [
        {"command": "python -m runtime.dispatch.hooks Stop"},
        {"command": "python /x/hooks/run.py"},
    ]
    _write(tmp_path, {"hooks": {"Stop": [{"hooks": studio}, _OTHER]}})

    assert retire_studio_hooks(tmp_path) == 1

    after = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert after["hooks"]["Stop"] == [_OTHER]


def test_a_user_hook_beside_a_studio_hook_in_the_event_the_check_reads_is_still_found(tmp_path):
    _write(
        tmp_path,
        {
            "hooks": {
                "UserPromptSubmit": [
                    {"hooks": [{"command": "python -m runtime.dispatch.hooks"}, _OTHER["hooks"][0]]}
                ]
            }
        },
    )
    assert _check_dispatcher_hooks(tmp_path) is True


def test_the_shapes_the_old_installers_wrote_are_all_retired(tmp_path):
    """The files-mode shape of the old template, the legacy runpy one-liner for the emitter, the
    case variants a Windows path takes, and the #879 enforcement groups."""
    shapes = [
        '"C:\\Python312\\python.exe" "D:/work/x/.claude/hooks/run.py" Stop',
        "python C:\\x\\emitters\\claude_code\\run.py Stop",
        "python C:\\X\\Emitters\\Claude_Code\\Run.py Stop",
        "python -c \"import runpy; runpy.run_path(str(root/'emitters'/'claude_code'/'run.py'))\"",
        f"{_APP_PYTHON} -I -X utf8 -m runtime.hooks.meta.on-edit-enforce",
        f"{_APP_PYTHON} -I -X utf8 -m runtime.hooks.meta.on-stop-enforce",
    ]
    groups = [{"hooks": [{"command": c}]} for c in shapes]
    _write(tmp_path, {"hooks": {"Stop": groups + [_OTHER]}})

    assert retire_studio_hooks(tmp_path) == len(shapes)

    after = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert after["hooks"]["Stop"] == [_OTHER]


def test_a_command_that_is_not_text_is_not_studios_and_does_not_stop_the_walk(tmp_path):
    odd = {"hooks": [{"command": None}, {"command": 7}, {"command": ["python", "-m", "x"]}]}
    _write(
        tmp_path,
        {
            "hooks": {
                "UserPromptSubmit": [
                    odd,
                    {"hooks": [{"command": "python -m runtime.dispatch.hooks"}]},
                ]
            }
        },
    )
    assert _check_dispatcher_hooks(tmp_path) is True
    assert retire_studio_hooks(tmp_path) == 1
    after = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert after["hooks"]["UserPromptSubmit"] == [odd]
