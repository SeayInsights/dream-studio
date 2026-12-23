"""Reject untrusted provider archives before importing into the run clone."""

from __future__ import annotations

import io
import os
import tarfile

import pytest

from core.verified_runs.provider_container import _import_output, _read_output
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
