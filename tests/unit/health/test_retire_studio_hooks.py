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
