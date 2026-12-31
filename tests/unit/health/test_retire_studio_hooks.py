"""``ds doctor --fix`` retires Studio's hook groups itself; it no longer shells out to a command.

``ds integrate install`` used to do this. It no longer exists, so the fix has to be the doctor's
own: remove Studio's groups from the root it examined, leave every other group and key alone, and
write nothing when there was nothing to remove.
"""

from __future__ import annotations

import json

import pytest

from core.health.doctor_checks import _check_dispatcher_hooks, retire_studio_hooks

_STUDIO_MANAGED = {
    "dream_studio_managed": True,
    "hooks": [{"type": "command", "command": "python -m runtime.dispatch.hooks Stop"}],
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
    "python /x/runtime/dispatch/hooks.py.bak",
    "node /x/emitters/claude_code/run.py",
    # a user's own scripts that happen to be called hooks/run.py (an absent or foreign root)
    "python ~/myproject/hooks/run.py Stop",
    "python3 /home/runner/myproject/hooks/run.py PostToolUse",
    "python /srv/app/.git/hooks/run.py",
    "python /home/runner/.husky/hooks/run.py",
    "py -3 /opt/tool/hooks/dispatch/hooks.py",
    # a command that only STARTS with Studio's, and a one-liner that only contains its text
    "python -m emitters.claude_code.run Stop && ~/bin/mine.sh",
    "python -m runtime.dispatch.hooks Stop > ~/stop.log",
    "python -c \"import runpy; runpy.run_path('mine.py') # 'dispatch'/'hooks.py'\"",
    # quoting a shell reads differently from a simple split: nothing here is provably Studio's
    'python -m runtime.dispatch.hooks \\" ; ~/bin/mine.sh \\"',
    "python -m runtime.dispatch.hooks \\' ; ~/bin/mine.sh \\'",
    'python -m runtime.dispatch.hooks "$(~/bin/mine.sh)"',
    'python -m runtime.dispatch.hooks "`~/bin/mine.sh`"',
    'python -m runtime.dispatch.hooks "Stop ; ~/bin/mine.sh',
    # a native binary of the user's own, and the old installer's with something else around it
    "/usr/local/bin/ds-enqueue PostToolUse",
    "/x/runtime/hooks/enqueue-native/target/release/ds-enqueue Stop extra",
)


def _one_liner(var, path, event):
    """The ``python -c`` command the first installer wrote (hooks/hooks.json, 04c4fe67)."""
    return (
        'python -c "import os,pathlib,runpy,sys; root=pathlib.Path(os.environ.get('
        f"'CLAUDE_PLUGIN_ROOT') or os.getcwd()).resolve(); {var}=next((p/{path} for p in "
        f"(root,*root.parents) if (p/{path}).is_file()),None); sys.argv=[str({var}),'{event}']; "
        f"(runpy.run_path(str({var}),run_name='__main__') if {var} else None); sys.exit(0)\""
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
        {"command": f"python {tmp_path}/hooks/run.py"},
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
        f'"C:\\Python312\\python.exe" "{tmp_path}/hooks/run.py" Stop',
        f"python {tmp_path}/hooks/dispatch/hooks.py UserPromptSubmit",
        "python C:\\x\\emitters\\claude_code\\run.py Stop",
        "python C:\\X\\Emitters\\Claude_Code\\Run.py Stop",
        _one_liner("emitter", "'emitters'/'claude_code'/'run.py'", "Stop"),
        _one_liner("script", "'runtime'/'hooks'/'enqueue.py'", "PostToolUse"),
        f"{_APP_PYTHON} -I -X utf8 -m runtime.hooks.meta.on-edit-enforce",
        f"{_APP_PYTHON} -I -X utf8 -m runtime.hooks.meta.on-stop-enforce",
        '"D:/repo/runtime/hooks/enqueue-native/target/release/ds-enqueue.exe" PostToolUse',
        "/x/runtime/hooks/enforce-native/target/release/ds-enforce",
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


def test_a_hook_group_with_no_hooks_in_it_is_kept(tmp_path):
    """``all([])`` is true: an empty group must not be mistaken for one that is all Studio's."""
    _write(tmp_path, {"hooks": {"Stop": [{"hooks": []}, {}, {"matcher": "*", "hooks": []}]}})
    before = (tmp_path / "settings.json").read_bytes()

    assert retire_studio_hooks(tmp_path) == 0

    assert (tmp_path / "settings.json").read_bytes() == before


def test_a_flagged_group_is_retired_only_when_it_holds_no_hook_of_the_users(tmp_path):
    """The ``dream_studio_managed`` flag no longer makes the hooks inside a group Studio's: the
    installer that wrote it is gone and a user may have put a hook of their own beside it."""
    flagged_with_mine = {"dream_studio_managed": True, "hooks": _OTHER["hooks"]}
    flagged_mixed = {
        "dream_studio_managed": True,
        "hooks": [{"command": "python -m runtime.dispatch.hooks Stop"}, *_OTHER["hooks"]],
    }
    flagged_empty = {"dream_studio_managed": True}
    flagged_nothing = {"dream_studio_managed": True, "hooks": []}
    unflagged_empty = {"hooks": []}
    _write(
        tmp_path,
        {
            "hooks": {
                "Stop": [
                    flagged_with_mine,
                    flagged_mixed,
                    flagged_empty,
                    flagged_nothing,
                    unflagged_empty,
                ]
            }
        },
    )

    assert retire_studio_hooks(tmp_path) == 3

    after = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert after["hooks"]["Stop"] == [
        flagged_with_mine,
        {"dream_studio_managed": True, "hooks": _OTHER["hooks"]},
        unflagged_empty,
    ]


def test_a_studio_command_chained_to_a_user_command_is_kept_whole_for_every_operator(tmp_path):
    for operator in ("&&", ";", "||", "|", "&", ">", ">>", "<", "2>&1", "\n", "$(", "`"):
        command = f"python -m emitters.claude_code.run Stop {operator} ~/bin/mine.sh"
        _write(tmp_path, {"hooks": {"Stop": [{"hooks": [{"command": command}]}]}})
        before = (tmp_path / "settings.json").read_bytes()

        assert retire_studio_hooks(tmp_path) == 0, operator
        assert (tmp_path / "settings.json").read_bytes() == before, operator


def test_a_users_own_hooks_run_py_under_the_config_root_is_kept_and_a_missing_one_is_not(tmp_path):
    """Under ``<claude_dir>/hooks`` the file decides: gone, or the old installer's copy, is Studio's;
    one that exists with no signature is the user's. Elsewhere it never counts, even when the
    name is the same."""
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    script = f"python {hooks_dir}/run.py PostToolUse"
    foreign = {"hooks": [{"command": "python /opt/tool/hooks/run.py PostToolUse"}]}
    _write(tmp_path, {"hooks": {"PostToolUse": [{"hooks": [{"command": script}]}, foreign]}})
    (hooks_dir / "run.py").write_text("print('mine')\n", encoding="utf-8")
    before = (tmp_path / "settings.json").read_bytes()

    assert retire_studio_hooks(tmp_path) == 0
    assert (tmp_path / "settings.json").read_bytes() == before

    (hooks_dir / "run.py").unlink()
    assert retire_studio_hooks(tmp_path) == 1
    after = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert after["hooks"]["PostToolUse"] == [foreign]


def test_the_compiled_hooks_of_the_old_installer_go_flagged_or_not_and_a_users_own_stays(tmp_path):
    ours = [
        '"D:/repo/runtime/hooks/enqueue-native/target/release/ds-enqueue.exe" PostToolUse',
        "/x/runtime/hooks/enforce-native/target/release/ds-enforce",
    ]
    mine = {"hooks": [{"command": "/opt/mine/target/release/ds-enforce"}]}
    groups = [{"dream_studio_managed": True, "hooks": [{"command": c}]} for c in ours]
    groups += [{"hooks": [{"command": c}]} for c in ours]
    groups.append(mine)
    _write(tmp_path, {"hooks": {"PostToolUse": groups}})

    assert retire_studio_hooks(tmp_path) == 4

    after = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert after["hooks"]["PostToolUse"] == [mine]


def test_a_run_py_that_exists_and_cannot_be_read_keeps_its_hook(tmp_path):
    """A directory named run.py holding a __main__.py is not "a file that is gone"."""
    (tmp_path / "hooks" / "run.py").mkdir(parents=True)
    (tmp_path / "hooks" / "run.py" / "__main__.py").write_text("print(1)\n", encoding="utf-8")
    command = f"python {tmp_path}/hooks/run.py Stop"
    _write(tmp_path, {"hooks": {"Stop": [{"hooks": [{"command": command}]}]}})
    before = (tmp_path / "settings.json").read_bytes()

    assert _check_dispatcher_hooks(tmp_path) is False
    assert retire_studio_hooks(tmp_path) == 0
    assert (tmp_path / "settings.json").read_bytes() == before


@pytest.mark.parametrize(
    "command",
    [
        "python -m runtime.dispatch.hooks Stop # don't\nnotify-send mine\n# it's done",
        "python -m runtime.dispatch.hooks Stop\rnotify-send mine",
        "python /x/emitters/claude_code/run.py/ Stop",
    ],
)
def test_a_command_the_doctor_cannot_prove_is_studios_is_kept_whole(tmp_path, command):
    """A comment never hides the user's next line, a bare carriage return separates commands, and
    a script path no file can have is not the old emitter: the group stays."""
    group = {"hooks": [{"type": "command", "command": command}]}
    _write(tmp_path, {"hooks": {"UserPromptSubmit": [group]}})
    assert _check_dispatcher_hooks(tmp_path) is False
    assert retire_studio_hooks(tmp_path) == 0
    after = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert after["hooks"]["UserPromptSubmit"] == [group]


def test_a_studio_command_with_a_trailing_comment_or_carriage_return_is_retired(tmp_path):
    comment = {"hooks": [{"command": "python -m runtime.dispatch.hooks Stop # it's retired"}]}
    cr = {"hooks": [{"command": "python -m emitters.claude_code.run Stop\r"}]}
    _write(tmp_path, {"hooks": {"UserPromptSubmit": [comment, cr, _OTHER]}})
    assert retire_studio_hooks(tmp_path) == 2
    after = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert after["hooks"]["UserPromptSubmit"] == [_OTHER]
