"""Tests for Studio code-root resolution, version reporting, and update checks."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import core.config.paths as lp  # noqa: E402
from core.config.paths import user_data_dir_writable  # noqa: E402


@pytest.fixture(autouse=True)
def no_ambient_claude_identity(monkeypatch):
    """The plugin cache these tests build lives under ``<home>/.claude``, which is where the
    version check looks only when ``CLAUDE_CONFIG_DIR`` is unset. An operator running a second
    Claude Code identity has it set in every shell, and the cache-mismatch test then looked in
    that identity's directory and failed."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)


# ── plugin_root: code root remains valid without a catalog ─────────────


def test_plugin_root_uses_code_root_when_no_markers(monkeypatch):
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    orig_is_file = Path.is_file
    orig_is_dir = Path.is_dir

    def no_plugin_json(self):
        if ".claude-plugin" in str(self) and self.name == "plugin.json":
            return False
        if self.name == "packs.yaml":  # the code-root fallback's other marker
            return False
        return orig_is_file(self)

    def no_skills_or_rules(self):
        if self.name in ("skills", "rules"):
            return False
        return orig_is_dir(self)

    monkeypatch.setattr(Path, "is_file", no_plugin_json)
    monkeypatch.setattr(Path, "is_dir", no_skills_or_rules)
    assert lp.plugin_root() == lp.code_root()


# ── Studio version is independent of the retired Claude marketplace ────────


def test_studio_version_reads_shipped_version_without_plugin(tmp_path, monkeypatch):
    (tmp_path / "VERSION").write_text("1.2.3\n", encoding="utf-8")
    monkeypatch.setattr(lp, "code_root", lambda: tmp_path)
    monkeypatch.setattr(lp, "plugin_root", lambda: (_ for _ in ()).throw(RuntimeError("no plugin")))
    assert lp.studio_version() == "1.2.3"
    assert lp.plugin_version() == "1.2.3"


def test_studio_version_returns_unknown_when_version_file_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(lp, "code_root", lambda: tmp_path)
    assert lp.studio_version() == "unknown"


def test_mcp_reports_studio_version_without_plugin(tmp_path, monkeypatch):
    from integrations.mcp.server import _server_version

    (tmp_path / "VERSION").write_text("2.3.4\n", encoding="utf-8")
    monkeypatch.setattr(lp, "code_root", lambda: tmp_path)
    monkeypatch.setattr(lp, "plugin_root", lambda: (_ for _ in ()).throw(RuntimeError("no plugin")))
    assert _server_version() == "2.3.4"


# ── user_data_dir_writable (lines 112-120) ────────────────────────────────


def test_user_data_dir_writable_returns_true(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert user_data_dir_writable() is True


def test_user_data_dir_writable_returns_false_on_oserror(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    from unittest.mock import patch

    with patch.object(Path, "mkdir", side_effect=OSError("permission denied")):
        assert user_data_dir_writable() is False


# ── check_for_update ──────────────────────────────────────────────────────


def test_check_for_update_unknown_version_returns_early(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(lp, "plugin_version", lambda: "unknown")
    lp.check_for_update()  # must not make any network call or raise


def test_check_for_update_sentinel_skips_request(tmp_path, monkeypatch):
    import datetime

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(lp, "plugin_version", lambda: "1.0.0")
    today = datetime.date.today().isoformat()
    state = tmp_path / ".dream-studio" / "state"
    state.mkdir(parents=True)
    (state / f".update-checked-{today}").write_text("", encoding="utf-8")
    # If this makes a real network call it would fail — sentinel prevents it
    lp.check_for_update()


def test_check_for_update_no_newer_version(tmp_path, monkeypatch):
    from unittest.mock import MagicMock, patch
    import json

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("DREAM_STUDIO_HOME", raising=False)
    monkeypatch.setattr(lp, "plugin_version", lambda: "1.0.0")
    response_data = json.dumps({"tag_name": "v1.0.0"}).encode()
    mock_resp = MagicMock()
    mock_resp.read.return_value = response_data
    mock_resp.__enter__ = lambda s: s
    mock_resp.__exit__ = MagicMock(return_value=False)
    with patch("urllib.request.urlopen", return_value=mock_resp):
        lp.check_for_update()
    sentinel = tmp_path / ".dream-studio" / "state"
    assert any(f.name.startswith(".update-checked-") for f in sentinel.iterdir())


def test_check_for_update_newer_version_prints_notice(tmp_path, monkeypatch, capsys):
    from unittest.mock import MagicMock, patch
    import json

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("DREAM_STUDIO_HOME", raising=False)
    monkeypatch.setattr(lp, "plugin_version", lambda: "1.0.0")
    response_data = json.dumps({"tag_name": "v1.1.0"}).encode()
    mock_resp = MagicMock()
    mock_resp.read.return_value = response_data
    mock_resp.__enter__ = lambda s: s
    mock_resp.__exit__ = MagicMock(return_value=False)
    with patch("urllib.request.urlopen", return_value=mock_resp):
        lp.check_for_update()
    captured = capsys.readouterr()
    assert "Update available" in captured.err
    assert "v1.1.0" in captured.err
    assert "ds self-install --help" in captured.err


def test_check_for_update_network_failure_swallowed(tmp_path, monkeypatch):
    from unittest.mock import patch

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(lp, "plugin_version", lambda: "1.0.0")
    with patch("urllib.request.urlopen", side_effect=OSError("network unreachable")):
        lp.check_for_update()  # must not raise


def test_check_for_update_empty_tag_returns_early(tmp_path, monkeypatch):
    from unittest.mock import MagicMock, patch

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(lp, "plugin_version", lambda: "1.0.0")
    response_data = json.dumps({"tag_name": ""}).encode()
    mock_resp = MagicMock()
    mock_resp.read.return_value = response_data
    mock_resp.__enter__ = lambda s: s
    mock_resp.__exit__ = MagicMock(return_value=False)
    with patch("urllib.request.urlopen", return_value=mock_resp):
        lp.check_for_update()  # empty tag_name → early return (line 159)


def test_check_for_update_invalid_version_handles_valueerror(tmp_path, monkeypatch):
    from unittest.mock import MagicMock, patch

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(lp, "plugin_version", lambda: "1.0.0")
    response_data = json.dumps({"tag_name": "v2.x.0"}).encode()
    mock_resp = MagicMock()
    mock_resp.read.return_value = response_data
    mock_resp.__enter__ = lambda s: s
    mock_resp.__exit__ = MagicMock(return_value=False)
    with patch("urllib.request.urlopen", return_value=mock_resp):
        lp.check_for_update()  # "2.x.0" → ValueError in _ver → (0,) ≤ (1,0,0) → no update


def test_check_for_update_does_not_read_retired_plugin_root(tmp_path, monkeypatch, capsys):
    from unittest.mock import MagicMock, patch

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("DREAM_STUDIO_HOME", raising=False)
    monkeypatch.setattr(lp, "plugin_version", lambda: "1.0.0")

    monkeypatch.setattr(lp, "plugin_root", lambda: (_ for _ in ()).throw(RuntimeError("no plugin")))
    response_data = json.dumps({"tag_name": "v2.0.0"}).encode()
    mock_resp = MagicMock()
    mock_resp.read.return_value = response_data
    mock_resp.__enter__ = lambda s: s
    mock_resp.__exit__ = MagicMock(return_value=False)
    with patch("urllib.request.urlopen", return_value=mock_resp):
        lp.check_for_update()

    captured = capsys.readouterr()
    assert "Update available" in captured.err
    assert "ds self-install --help" in captured.err
