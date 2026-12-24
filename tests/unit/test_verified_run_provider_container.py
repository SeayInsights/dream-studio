"""Reject untrusted provider archives before importing into the run clone."""

from __future__ import annotations

import io
import hashlib
import json
import os
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.verified_runs.provider_container import (
    DEFAULT_PROVIDER_IMAGE,
    ProviderContainer,
    _import_output,
    _read_output,
    ensure_provider_image,
)
from core.verified_runs.protected_checks import IsolationUnavailable


@pytest.mark.parametrize(
    "name",
    [
        "../outside",
        "/absolute",
        ".git/config",
        "src/.claude/settings.json",
        "evil:stream",
        "src\\outside",
    ]
    + (["NUL", "COM1.txt"] if os.name == "nt" else []),
)
def test_rejects_archive_escape_or_control_state(tmp_path, monkeypatch, name):
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as archive:
        data = b"evil"
        entry = tarfile.TarInfo(name)
        entry.size = len(data)
        archive.addfile(entry, io.BytesIO(data))

    class Result:
        def __init__(self):
            self.returncode = 0
            self.stdout = io.BytesIO(payload.getvalue())

        def wait(self):
            return self.returncode

        def poll(self):
            return self.returncode

        def kill(self):
            self.returncode = -1

    monkeypatch.setattr(
        "core.verified_runs.provider_container.subprocess.Popen", lambda *a, **kw: Result()
    )
    with pytest.raises(IsolationUnavailable):
        _read_output("a" * 12, tmp_path / "output")
    assert not (tmp_path / "outside").exists()


def test_import_handles_file_directory_type_changes(tmp_path):
    clone = tmp_path / "clone"
    output = tmp_path / "output"
    clone.mkdir()
    output.mkdir()
    (clone / "module").write_text("old", encoding="utf-8")
    (clone / "old_dir").mkdir()
    (clone / "old_dir" / "old.txt").write_text("old", encoding="utf-8")
    (output / "module").mkdir()
    (output / "module" / "new.py").write_text("new", encoding="utf-8")
    (output / "old_dir").write_text("new", encoding="utf-8")

    _import_output(output, clone)

    assert (clone / "module" / "new.py").read_text(encoding="utf-8") == "new"
    assert (clone / "old_dir").read_text(encoding="utf-8") == "new"


def test_failed_container_cleanup_refuses_to_report_finished(tmp_path, monkeypatch):
    calls: list[tuple[str, ...]] = []

    def docker(*args):
        calls.append(args)
        raise IsolationUnavailable("daemon could not remove container")

    monkeypatch.setattr("core.verified_runs.provider_container._docker", docker)
    container = ProviderContainer(tmp_path, "test-image", ("true",), {})
    container.container = "a" * 12

    with pytest.raises(IsolationUnavailable, match="cleanup could not be confirmed"):
        container.finish(import_files=False)

    assert calls == [("rm", "--force", "a" * 12)]
    assert container.container == "a" * 12


def test_reused_default_image_must_match_the_shipped_recipe(monkeypatch):
    recipe = Path(__file__).resolve().parents[2] / "core" / "verified_runs" / "Dockerfile.provider"
    digest = hashlib.sha256(recipe.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    label = "org.dream-studio.provider-recipe-sha256"
    built = []

    monkeypatch.setattr(
        "core.verified_runs.provider_container._docker",
        lambda *args: SimpleNamespace(stdout=json.dumps({label: digest})),
    )
    monkeypatch.setattr(
        "core.verified_runs.provider_container.subprocess.run",
        lambda *args, **kwargs: built.append((args, kwargs)),
    )
    ensure_provider_image(DEFAULT_PROVIDER_IMAGE)
    assert built == []

    monkeypatch.setattr(
        "core.verified_runs.provider_container._docker",
        lambda *args: SimpleNamespace(stdout=json.dumps({label: "stale-recipe"})),
    )

    def rebuild(args, **kwargs):
        built.append((args, kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("core.verified_runs.provider_container.subprocess.run", rebuild)
    ensure_provider_image(DEFAULT_PROVIDER_IMAGE)
    assert built[0][0][:3] == ["docker", "build", "--label"]
    assert built[0][0][3] == f"{label}={digest}"
    assert built[0][1]["input"] == recipe.read_text(encoding="utf-8")
