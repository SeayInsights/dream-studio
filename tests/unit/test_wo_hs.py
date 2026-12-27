"""Tests for WO-HS: handoff-spawner de-silencing and ds doctor check."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import patch

# ---------------------------------------------------------------------------
# Helper: load on-stop-dispatch without going through package machinery
# ---------------------------------------------------------------------------


def _load_dispatcher():
    spec = importlib.util.spec_from_file_location(
        "on_stop_dispatch_hs",
        Path(__file__).parent.parent.parent / "runtime" / "hooks" / "meta" / "on-stop-dispatch.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# _dispatch_handoff_continuation: import-failure path must emit visible warning
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _dispatch_handoff_continuation: spawn-failure path must emit visible warning
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _dispatch_handoff_continuation: stale/missing handoff — no warning, no crash
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _check_handoff_spawner: ds doctor check
# ---------------------------------------------------------------------------


def test_check_handoff_spawner_fail_missing(tmp_path):
    """_check_handoff_spawner returns fail when session_config.py does not exist."""
    from core.health.doctor import _check_handoff_spawner

    result = _check_handoff_spawner(tmp_path)
    assert result["status"] == "fail"
    assert result["spawn_importable"] is False


def test_check_handoff_spawner_fail_missing_function(tmp_path):
    """_check_handoff_spawner returns fail when spawn_new_session is absent from the module."""
    from core.health.doctor import _check_handoff_spawner

    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    (runtime_dir / "session_config.py").write_text(
        "# no spawn_new_session here\n", encoding="utf-8"
    )

    result = _check_handoff_spawner(tmp_path)
    assert result["status"] == "fail"
    assert result["spawn_importable"] is False
