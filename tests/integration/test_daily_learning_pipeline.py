"""Integration tests for the daily learning pipeline: lesson_queue lists drafts."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Ensure hooks/ is importable (mirrors conftest.py convention)
_HOOKS_DIR = Path(__file__).resolve().parents[2] / "hooks"
if str(_HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOKS_DIR))

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Redirect HOME/USERPROFILE/Path.home to a tmp dir for every test.

    This makes paths.meta_dir() resolve to tmp_path/.dream-studio/meta so no
    real user state is read or written during the test suite.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    # user_data_dir() checks DREAM_STUDIO_HOME before Path.home(); clear it so
    # the monkeypatched home is used and tests don't share the conftest spool dir.
    monkeypatch.delenv("DREAM_STUDIO_HOME", raising=False)
    return tmp_path


# ---------------------------------------------------------------------------
# Test cases
# ---------------------------------------------------------------------------


def test_lesson_queue_list_empty(isolated_home, capsys):
    """lesson_queue handles an empty raw_lessons DB gracefully."""
    import importlib.util

    # Load lesson_queue via the scripts/ shim (which re-exports from interfaces/cli/)
    _SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
    spec = importlib.util.spec_from_file_location("lesson_queue", _SCRIPTS_DIR / "lesson_queue.py")
    lq = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lq)

    # Build the args THROUGH THE REAL PARSER, never by hand.
    #
    # This used to be `argparse.Namespace(promoted=False, rejected=False, pending=True, ...)`,
    # a hand-written stand-in for whatever `build_parser` produces. When the lesson loop grew
    # its terminus and `cmd_list` gained an `--applied` branch, the parser gained the flag and
    # this namespace did not, so `args.applied` raised AttributeError -- in the full suite,
    # which is post-merge only, so main went red with every PR smoke green.
    #
    # A namespace assembled by hand is a second, silent copy of the parser's contract. Parsing
    # real argv keeps one copy: a flag added here arrives automatically, and a flag REMOVED
    # from the parser fails this test instead of passing against a field nothing reads.
    args = lq.build_parser().parse_args(["list", "--pending"])
    assert args.func is lq.cmd_list, "the parser no longer routes `list` to cmd_list"
    args.func(args)

    captured = capsys.readouterr()
    # Should not raise and should mention 0 lessons or "no lessons found"
    assert (
        "0" in captured.out or "no lessons" in captured.out.lower()
    ), f"Expected empty-state output, got: {captured.out!r}"
