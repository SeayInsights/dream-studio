"""A hook command is Dream Studio's only by its exact shape.

``studio_hook_cases.json`` is the list of commands and answers (some name a config root and the
files that exist, as a table, so no case reads the machine); ``rust/ds-install/tests/
studio_hook_cases.rs`` runs the same file through the Rust port, and
``test_studio_hook_targets_agree.py`` checks that it does.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from core.health import studio_hook_command
from core.health.studio_hook_command import is_studio_hook_command

_CASES = json.loads(Path(__file__).with_name("studio_hook_cases.json").read_text("utf-8"))


def _head_of(files):
    """A file is its text, ``{"unreadable": true}``, or (not listed) gone."""

    def head_of(path):
        if path not in files:
            return None
        value = files[path]
        return value if isinstance(value, str) else studio_hook_command.UNREADABLE

    return head_of


def _judge(case):
    return is_studio_hook_command(
        case["command"],
        windows=case["windows"],
        claude_dir=case.get("claude_dir"),
        head_of=_head_of(case.get("files", {})),
    )


@pytest.mark.parametrize("case", _CASES, ids=[f"{c['studio']}:{c['why']}" for c in _CASES])
def test_a_command_is_studios_exactly_when_the_cases_say_so(case):
    assert _judge(case) is case["studio"]


_STUDIO = "python -m runtime.dispatch.hooks Stop"
_OTHER_STUDIO = "python -m emitters.claude_code.run Stop"
_USERS = "notify-send mine"
_SEPARATORS = (";", "\n", "\r", "\r\n", " && ", " || ", " | ")
_COMMENTS = (
    ("", ""),
    (" # don't", " # it's"),
    (' # say "hi', ' # say "bye'),
    (" #don't", " #it's"),
)


def test_the_cases_cover_both_answers_and_both_hosts():
    assert {c["studio"] for c in _CASES} == {True, False}
    assert {c["windows"] for c in _CASES} == {True, False}
    assert any("claude_dir" in c for c in _CASES) and any("files" in c for c in _CASES)
    assert len(_CASES) >= 300


def test_the_cases_hold_every_comment_and_separator_shape_and_the_path_shapes():
    """The cases are what both implementations are held to, so a shape that is not in them is one
    only Python is held to (or nobody): every comment x separator x who-comes-next shape, the
    trailing-separator paths of all three kinds, a path spelled for another host, a drive-relative
    path, and a head that is only a shebang line."""
    answers = {(c["command"], c["windows"]): c["studio"] for c in _CASES}
    for sep in _SEPARATORS:
        for first, last in _COMMENTS:
            for second, studio in ((_OTHER_STUDIO, True), (_USERS, False)):
                command = _STUDIO + first + sep + second + last
                assert answers.get((command, False)) is studio, repr(command)
    commands = [c["command"] for c in _CASES]
    for needle in (
        "hooks/run.py/ ",
        "hooks/run.py/. ",
        "/run.py/ ",
        "/ds-enqueue/ ",
        "/ds-enqueue.exe/",
        "\\hooks\\run.py\\ ",
        "python \\home\\runner\\.claude\\hooks\\run.py ",
        "python C:x\\hooks\\run.py ",
    ):
        assert any(needle in command for command in commands), needle
    shebang_only = [
        c
        for c in _CASES
        if any(
            t.startswith(("#!", "\ufeff#!")) and "\n" not in t
            for t in c.get("files", {}).values()
            if isinstance(t, str)
        )
    ]
    assert len(shebang_only) >= 4 and not any(c["studio"] for c in shebang_only)


@pytest.mark.parametrize(
    "command",
    [
        None,
        5,
        True,
        ["python", "-m", "runtime.dispatch.hooks"],
        {"python -m runtime.dispatch.hooks": 1},
    ],
)
def test_a_command_that_is_not_text_is_never_studios(command):
    assert is_studio_hook_command(command) is False


def test_the_other_emitter_module_is_not_matched():
    """``emitters.claude_code.other`` shares a package with a studio module and is not one."""
    for command in (
        "python -m emitters.claude_code.other",
        "C:\\app\\python.exe -I -X utf8 -m emitters.claude_code.other Stop",
    ):
        assert is_studio_hook_command(command, windows=False) is False
        assert is_studio_hook_command(command, windows=True) is False


def test_a_script_under_hooks_reads_the_real_file_system(tmp_path):
    """The default head reader is the file system: a file with the signature is Studio's, one
    without is the user's, one that is gone is judged by its name and place."""
    config = tmp_path / ".claude"
    (config / "hooks" / "dispatch").mkdir(parents=True)
    command = f"python {config}/hooks/run.py Stop"
    assert is_studio_hook_command(command, claude_dir=config) is True  # gone
    (config / "hooks" / "run.py").write_text("print('mine')\n", encoding="utf-8")
    assert is_studio_hook_command(command, claude_dir=config) is False  # the user's own
    (config / "hooks" / "run.py").write_text(
        '"""Spool emitter for Claude Code hooks."""\n', encoding="utf-8"
    )
    assert is_studio_hook_command(command, claude_dir=config) is True  # the old copy
    other = tmp_path / ".claude-work" / "hooks"
    other.mkdir(parents=True)
    foreign = f"python {other}/run.py Stop"
    assert is_studio_hook_command(foreign, claude_dir=config) is False  # gone, not ours
    (other / "run.py").write_text('"""Spool emitter for Claude Code hooks."""\n', encoding="utf-8")
    assert is_studio_hook_command(foreign, claude_dir=config) is True  # another root's copy


def test_the_table_is_spelled_in_the_case_the_comparison_folds_to():
    """A target with a capital letter could never match on a host that folds case."""
    table = studio_hook_command._TARGETS
    spelled = [
        *table["modules"],
        *table["scripts"],
        *table["hooks_dir_files"],
        *table["native_commands"],
    ]
    assert spelled and all(t == t.encode("ascii").decode().lower() for t in spelled)
    assert all(table[key] for key in ("modules", "scripts", "one_liner_paths", "one_liner"))
    assert table["retired_stub_marker"] and all(table["hooks_dir_files"].values())


def test_every_one_liner_path_builds_a_command_the_template_accepts():
    table = studio_hook_command._TARGETS
    for path in table["one_liner_paths"]:
        code = (
            table["one_liner"]
            .replace("{v}", "target")
            .replace("{path}", path)
            .replace("{args}", ",'Stop'")
        )
        assert studio_hook_command._is_studio_one_liner(code), path


_SIGNED = '"""Spool emitter for Claude Code hooks."""\n'


def _run_py(tmp_path):
    hooks = tmp_path / ".claude" / "hooks"
    hooks.mkdir(parents=True)
    return tmp_path / ".claude", hooks / "run.py"


def _judged(config):
    return is_studio_hook_command(f"python {config}/hooks/run.py Stop", claude_dir=config)


def test_only_a_missing_name_is_gone(tmp_path):
    config, run_py = _run_py(tmp_path)
    assert studio_hook_command.read_head(str(run_py)) is None
    assert studio_hook_command.read_head(str(config / "no" / "run.py")) is None
    (tmp_path / "plain").write_text("x", encoding="utf-8")
    assert studio_hook_command.read_head(str(tmp_path / "plain" / "run.py")) is None
    assert _judged(config) is True  # gone: judged by its name and place


def test_a_directory_named_run_py_is_unreadable_and_kept(tmp_path):
    config, run_py = _run_py(tmp_path)
    run_py.mkdir()
    (run_py / "__main__.py").write_text("print('an app')\n", encoding="utf-8")
    assert studio_hook_command.read_head(str(run_py)) is studio_hook_command.UNREADABLE
    assert _judged(config) is False


def test_a_dangling_link_is_unreadable_and_kept(tmp_path):
    config, run_py = _run_py(tmp_path)
    try:
        os.symlink(tmp_path / "nope.py", run_py)
    except (OSError, NotImplementedError):
        pytest.skip("no right to make a link here")
    assert studio_hook_command.read_head(str(run_py)) is studio_hook_command.UNREADABLE
    assert _judged(config) is False


def test_a_link_to_a_file_is_read_through(tmp_path):
    config, run_py = _run_py(tmp_path)
    target = tmp_path / "copy.py"
    target.write_text(_SIGNED, encoding="utf-8")
    try:
        os.symlink(target, run_py)
    except (OSError, NotImplementedError):
        pytest.skip("no right to make a link here")
    assert _judged(config) is True


def test_a_file_that_cannot_be_read_is_unreadable_and_kept(tmp_path, monkeypatch):
    """Whatever stops the open (denied, locked) is an error other than "not found"."""
    config, run_py = _run_py(tmp_path)
    run_py.write_text(_SIGNED, encoding="utf-8")
    real_open = open

    def refuse(path, *args, **kwargs):
        if os.path.normpath(str(path)) == str(run_py):
            raise PermissionError(13, "denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", refuse)
    assert studio_hook_command.read_head(str(run_py)) is studio_hook_command.UNREADABLE
    assert _judged(config) is False


@pytest.mark.skipif(os.name != "nt", reason="Windows access control lists")
def test_a_file_the_user_may_not_read_is_unreadable_and_kept(tmp_path):
    config, run_py = _run_py(tmp_path)
    run_py.write_text(_SIGNED, encoding="utf-8")
    user = os.environ["USERNAME"]
    subprocess.run(["icacls", str(run_py), "/deny", f"{user}:(R)"], capture_output=True)
    try:
        try:
            run_py.read_bytes()
        except OSError:
            assert studio_hook_command.read_head(str(run_py)) is studio_hook_command.UNREADABLE
            assert _judged(config) is False
        else:
            pytest.skip("an access control entry did not stop this account reading")
    finally:
        subprocess.run(["icacls", str(run_py), "/reset"], capture_output=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing modes")
def test_a_file_another_handle_holds_exclusively_is_unreadable_and_kept(tmp_path):
    import ctypes

    config, run_py = _run_py(tmp_path)
    run_py.write_text(_SIGNED, encoding="utf-8")
    kernel = ctypes.windll.kernel32
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateFileW(str(run_py), 0x80000000, 0, None, 3, 0x80, None)
    try:
        assert studio_hook_command.read_head(str(run_py)) is studio_hook_command.UNREADABLE
        assert _judged(config) is False
    finally:
        kernel.CloseHandle(handle)


def test_a_non_regular_file_is_never_opened(tmp_path, monkeypatch):
    """A pipe would block an open forever: the answer must come from the stat alone."""
    config, run_py = _run_py(tmp_path)
    run_py.write_text(_SIGNED, encoding="utf-8")
    real_stat = os.stat

    class Fifo:
        st_mode = stat.S_IFIFO | 0o600

    def stat_of(path, *args, **kwargs):
        return (
            Fifo()
            if os.path.normpath(str(path)) == str(run_py)
            else real_stat(path, *args, **kwargs)
        )

    def never(*args, **kwargs):
        raise AssertionError("a non-regular file was opened")

    monkeypatch.setattr(os, "stat", stat_of)
    monkeypatch.setattr("builtins.open", never)
    assert studio_hook_command.read_head(str(run_py)) is studio_hook_command.UNREADABLE


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_real_pipe_does_not_block_the_doctor(tmp_path):
    config, run_py = _run_py(tmp_path)
    os.mkfifo(run_py)
    answer = []
    worker = threading.Thread(target=lambda: answer.append(_judged(config)), daemon=True)
    worker.start()
    worker.join(10)
    assert answer == [False], "reading a pipe blocked or judged it Studio's"


def test_the_head_is_bounded(tmp_path):
    config, run_py = _run_py(tmp_path)
    run_py.write_bytes(b"a" * (3 * 1024 * 1024))
    head = studio_hook_command.read_head(str(run_py))
    assert isinstance(head, str) and len(head) == 4096


def test_an_error_other_than_not_found_is_unreadable_not_gone(tmp_path, monkeypatch):
    config, run_py = _run_py(tmp_path)
    run_py.write_text(_SIGNED, encoding="utf-8")
    monkeypatch.setattr(os, "lstat", lambda path: (_ for _ in ()).throw(PermissionError(13, "no")))
    assert studio_hook_command.read_head(str(run_py)) is studio_hook_command.UNREADABLE
    assert _judged(config) is False


def test_a_path_the_system_cannot_spell_is_unreadable_not_gone():
    assert studio_hook_command.read_head("hooks/\0/run.py") is studio_hook_command.UNREADABLE


def test_a_missing_directory_on_the_way_is_gone_whatever_the_system_calls_it(monkeypatch):
    def not_a_directory(path):
        raise NotADirectoryError(20, "not a directory")

    monkeypatch.setattr(os, "lstat", not_a_directory)
    assert studio_hook_command.read_head("/x/plain/run.py") is None


def test_a_link_whose_target_is_gone_is_unreadable_not_gone(tmp_path, monkeypatch):
    """The name is there (``lstat`` finds it) though what it points to is not (``stat`` fails)."""
    config, run_py = _run_py(tmp_path)
    run_py.write_text(_SIGNED, encoding="utf-8")
    real_stat = os.stat

    def stat_of(path, *args, **kwargs):
        if os.path.normpath(str(path)) == str(run_py):
            raise FileNotFoundError(2, "dangling")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat_of)
    assert studio_hook_command.read_head(str(run_py)) is studio_hook_command.UNREADABLE
    assert _judged(config) is False


@pytest.mark.parametrize("suffix", ["/", "/.", "/..", "//"])
def test_a_script_path_no_file_can_have_is_not_gone_even_where_the_file_is_there(tmp_path, suffix):
    """The file system answers "not a directory" for ``run.py/`` when ``run.py`` is a file, and a
    missing file is judged by its name and place, so the answer must not be read as "gone"."""
    config, run_py = _run_py(tmp_path)
    command = f"python {config}/hooks/run.py{suffix} Stop"
    assert is_studio_hook_command(command, claude_dir=config) is False  # no file yet
    run_py.write_text("print('mine')\n", encoding="utf-8")
    assert is_studio_hook_command(command, claude_dir=config) is False  # the user's own
    run_py.write_text(_SIGNED, encoding="utf-8")
    assert is_studio_hook_command(command, claude_dir=config) is False  # the old copy
    assert _judged(config) is True  # the same file, spelled as a file


def test_a_path_names_a_file_only_when_it_does_not_end_in_a_separator_or_a_dot():
    assert studio_hook_command._names_a_file("/x/hooks/run.py") is True
    assert studio_hook_command._names_a_file("C:\\x\\run.py") is True
    for path in ("/x/run.py/", "/x/run.py\\", "/x/run.py/.", ".", "x/"):
        assert studio_hook_command._names_a_file(path) is False, path
