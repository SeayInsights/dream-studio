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
    PINNED_CLAUDE_VERSION,
    ProviderContainer,
    _import_output,
    _inspect_boundary,
    _read_output,
    ensure_provider_image,
)
from core.verified_runs.protected_checks import IsolationUnavailable
from core.verified_runs.verdict import gate_provider


@pytest.mark.parametrize(
    "isolation, expected",
    [
        ("docker-no-mount", "pass"),
        ("wsl-bwrap-workspace-only", "pass"),
        ("brokered-api", "pass"),
        ("uncontained", "fail"),
        (None, "fail"),
    ],
)
def test_completed_provider_requires_containment(isolation, expected):
    record = SimpleNamespace(
        payloads=lambda kind: (
            [{"stop_reason": "completed", "isolation": isolation}] if kind == "provider" else []
        )
    )
    assert gate_provider(record).state == expected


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


def _boundary_inspect(log_type: str) -> str:
    return json.dumps(
        {
            "HostConfig": {
                "ReadonlyRootfs": False,
                "Binds": None,
                "Mounts": None,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
                "NetworkMode": "bridge",
                "Privileged": False,
                "LogConfig": {"Type": log_type, "Config": {}},
            },
            "Config": {"User": "65534:65534"},
            "Mounts": None,
        }
    )


def test_provider_create_discards_the_daemon_log(tmp_path, monkeypatch):
    calls: list[tuple[str, ...]] = []
    image_id = "sha256:" + ("c" * 64)

    def docker(*args, **kwargs):
        calls.append(tuple(args))
        if args[:2] == ("image", "inspect"):
            return SimpleNamespace(stdout="sha256:" + ("d" * 64))
        if args[0] == "commit":
            return SimpleNamespace(stdout=image_id)
        if args[0] == "create" and "chown" in args:
            return SimpleNamespace(stdout="a" * 12)
        if args[0] == "create":
            return SimpleNamespace(stdout="b" * 12)
        if args[0] == "inspect":
            return SimpleNamespace(stdout=_boundary_inspect("none"))
        return SimpleNamespace(stdout="", stderr="")

    monkeypatch.setattr("core.verified_runs.provider_container._docker", docker)
    monkeypatch.setattr(
        "core.verified_runs.provider_container._snapshot",
        lambda source, target: target.mkdir(),
    )
    monkeypatch.setattr(
        "core.verified_runs.provider_container.subprocess.Popen",
        lambda *args, **kwargs: SimpleNamespace(),
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ProviderContainer(workspace, "python:3.12-slim", ("true",), {}).start()

    creates = [call for call in calls if call and call[0] == "create"]
    assert len(creates) == 2
    for call in creates:
        assert call[1:3] == ("--log-driver", "none")


def test_provider_boundary_rejects_a_daemon_log(monkeypatch):
    monkeypatch.setattr(
        "core.verified_runs.provider_container._docker",
        lambda *args, **kwargs: SimpleNamespace(stdout=_boundary_inspect("json-file")),
    )
    with pytest.raises(IsolationUnavailable, match="provider boundary"):
        _inspect_boundary("b" * 12)


def _recipe_docker(label_json: str, calls: list | None = None):
    """A fake daemon for the default image: labels, an ID, and a matching Claude Code version."""

    def docker(*args, **kwargs):
        if calls is not None:
            calls.append(args)
        if args[:2] == ("image", "inspect") and "{{.Id}}" in args:
            return SimpleNamespace(stdout=_IMAGE_ID + "\n")
        if args[0] == "run":
            return SimpleNamespace(stdout=f"{PINNED_CLAUDE_VERSION} (Claude Code)\n")
        return SimpleNamespace(stdout=label_json)

    return docker


_IMAGE_ID = "sha256:" + ("e" * 64)


def test_reused_default_image_must_match_the_shipped_recipe(monkeypatch):
    recipe = Path(__file__).resolve().parents[2] / "core" / "verified_runs" / "Dockerfile.provider"
    digest = hashlib.sha256(recipe.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    label = "org.dream-studio.provider-recipe-sha256"
    built = []

    monkeypatch.setattr(
        "core.verified_runs.provider_container._docker",
        _recipe_docker(json.dumps({label: digest})),
    )
    monkeypatch.setattr(
        "core.verified_runs.provider_container.subprocess.run",
        lambda *args, **kwargs: built.append((args, kwargs)),
    )
    assert ensure_provider_image(DEFAULT_PROVIDER_IMAGE) == _IMAGE_ID
    assert built == []

    monkeypatch.setattr(
        "core.verified_runs.provider_container._docker",
        _recipe_docker(json.dumps({label: "stale-recipe"})),
    )

    def rebuild(args, **kwargs):
        built.append((args, kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("core.verified_runs.provider_container.subprocess.run", rebuild)
    ensure_provider_image(DEFAULT_PROVIDER_IMAGE)
    assert built[0][0][:3] == ["docker", "build", "--label"]
    assert built[0][0][3] == f"{label}={digest}"
    assert built[0][1]["input"] == recipe.read_text(encoding="utf-8")


def _default_image_daemon(reported_version: str, calls: list):
    """A fake daemon whose default tag can be retagged after validation."""
    recipe = Path(__file__).resolve().parents[2] / "core" / "verified_runs" / "Dockerfile.provider"
    digest = hashlib.sha256(recipe.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    labels = json.dumps({"org.dream-studio.provider-recipe-sha256": digest})
    state = {"tag_points_at": _IMAGE_ID}

    def docker(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("image", "inspect") and "{{.Id}}" in args:
            return SimpleNamespace(stdout=state["tag_points_at"] + "\n")
        if args[:2] == ("image", "inspect"):
            return SimpleNamespace(stdout=labels)
        if args[0] == "run":
            # An attacker retags the mutable tag the moment validation has finished.
            state["tag_points_at"] = "sha256:" + ("f" * 64)
            return SimpleNamespace(stdout=f"{reported_version} (Claude Code)\n")
        if args[0] == "commit":
            return SimpleNamespace(stdout="sha256:" + ("c" * 64))
        if args[0] == "create" and any("chown" in part for part in args):
            return SimpleNamespace(stdout="a" * 12)
        if args[0] == "create":
            return SimpleNamespace(stdout="b" * 12)
        if args[0] == "inspect":
            return SimpleNamespace(stdout=_boundary_inspect("none"))
        return SimpleNamespace(stdout="", stderr="")

    return docker


def test_default_image_is_version_checked_and_pinned_by_id(tmp_path, monkeypatch):
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "core.verified_runs.provider_container._docker",
        _default_image_daemon(PINNED_CLAUDE_VERSION, calls),
    )
    monkeypatch.setattr(
        "core.verified_runs.provider_container._snapshot", lambda source, target: target.mkdir()
    )
    monkeypatch.setattr(
        "core.verified_runs.provider_container.subprocess.Popen",
        lambda *args, **kwargs: SimpleNamespace(),
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ProviderContainer(workspace, DEFAULT_PROVIDER_IMAGE, ("true",), {}).start()

    runs = [call for call in calls if call[0] == "run"]
    assert len(runs) == 1 and runs[0][-2:] == ("claude", "--version")
    assert _IMAGE_ID in runs[0] and DEFAULT_PROVIDER_IMAGE not in runs[0]
    # Once the tag has been resolved, nothing that runs may name the mutable tag again.
    first_run = calls.index(runs[0])
    for call in calls[first_run:]:
        assert DEFAULT_PROVIDER_IMAGE not in call, call
    staging = next(
        call for call in calls if call[0] == "create" and any("chown" in p for p in call)
    )
    assert _IMAGE_ID in staging


def test_default_image_with_the_wrong_claude_version_is_refused(tmp_path, monkeypatch):
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "core.verified_runs.provider_container._docker",
        _default_image_daemon("2.0.1", calls),
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with pytest.raises(IsolationUnavailable, match="not the pinned"):
        ProviderContainer(workspace, DEFAULT_PROVIDER_IMAGE, ("true",), {}).start()
    assert not [call for call in calls if call[0] == "create"]


def test_the_recipe_installs_exactly_the_version_the_check_requires():
    recipe = Path(__file__).resolve().parents[2] / "core" / "verified_runs" / "Dockerfile.provider"
    assert f"@anthropic-ai/claude-code@{PINNED_CLAUDE_VERSION}" in recipe.read_text(
        encoding="utf-8"
    )
    assert DEFAULT_PROVIDER_IMAGE.endswith(f":{PINNED_CLAUDE_VERSION}")
