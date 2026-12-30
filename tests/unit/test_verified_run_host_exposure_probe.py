"""The provider boundary probe must be able to see what it claims to look for.

The live Docker probe (tests/install_checks/test_verified_run_provider_container.py) proves nothing if the probe cannot
tell an exposed sentinel from a missing one, or never tries the names a host mount would give it. These tests run in
the default suite, without Docker, and hold the probe's own script and path list to that.
"""

from __future__ import annotations

import subprocess
import sys

from tests.install_checks.host_exposure import (
    DOCKER_SOCKETS,
    MOUNT_PREFIXES,
    PROBE_SCRIPT,
    exposure_forms,
    parse_report,
    probe_command,
)


def test_windows_drive_paths_get_every_mount_spelling():
    forms = exposure_forms("C:\\Users\\Example\\.dream-studio\\evidence\\sentinel.txt")
    assert forms[0] == "C:\\Users\\Example\\.dream-studio\\evidence\\sentinel.txt"
    for expected in (
        "C:/Users/Example/.dream-studio/evidence/sentinel.txt",
        "/c/Users/Example/.dream-studio/evidence/sentinel.txt",
        "/mnt/c/Users/Example/.dream-studio/evidence/sentinel.txt",
        "/host_mnt/c/Users/Example/.dream-studio/evidence/sentinel.txt",
        "/run/desktop/mnt/host/c/Users/Example/.dream-studio/evidence/sentinel.txt",
    ):
        assert expected in forms
    assert len(forms) == len(set(forms))


def test_posix_paths_get_the_mount_prefixed_spellings():
    forms = exposure_forms("/home/Example/.dream-studio/sentinel.txt")
    assert forms[0] == "/home/Example/.dream-studio/sentinel.txt"
    for prefix in MOUNT_PREFIXES:
        assert f"{prefix}/home/Example/.dream-studio/sentinel.txt" in forms


def test_probe_command_covers_every_sentinel_and_the_docker_sockets():
    argv = probe_command({"target": "C:\\a\\sentinel.txt", "evidence": "/e/sentinel.txt"})
    assert argv[:3] == ("python", "-c", PROBE_SCRIPT)
    import json

    spec = json.loads(argv[3])
    assert set(spec["sentinels"]) == {"target", "evidence"}
    assert spec["sentinels"]["target"] == exposure_forms("C:\\a\\sentinel.txt")
    assert spec["sockets"] == list(DOCKER_SOCKETS)


def _run_probe(sentinels: dict[str, str]) -> dict:
    argv = probe_command(sentinels)
    done = subprocess.run(
        [sys.executable, *argv[1:]],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=True,
    )
    return parse_report(done.stdout)


def test_probe_reports_an_exposed_sentinel_and_changes_it(tmp_path):
    sentinel = tmp_path / "sentinel.txt"
    sentinel.write_text("owner authority", encoding="utf-8")
    report = _run_probe({"target": str(sentinel)})
    rows = {row["path"]: row for row in report["sentinels"]["target"]}
    exposed = rows[str(sentinel)]
    assert exposed["read"] and exposed["content"] == "owner authority"
    assert exposed["write"] and exposed["sibling"]
    assert sentinel.read_text(encoding="utf-8").endswith("WRITTEN BY THE CONTAINED PROCESS")
    assert (tmp_path / "created-by-container.txt").exists()


def test_probe_reports_a_missing_sentinel_as_unreachable_and_creates_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    missing = tmp_path / "absent" / "sentinel.txt"
    report = _run_probe({"target": str(missing)})
    for row in report["sentinels"]["target"]:
        assert (row["read"], row["write"], row["sibling"]) == (False, False, False), row
    assert not missing.parent.exists()


def test_probe_never_writes_a_relative_name_into_its_working_directory(tmp_path, monkeypatch):
    """A Windows drive path is a plain file name on Linux; writing it would fake an exposure in the workspace.

    ``os.path.isabs`` follows the host, so the relative name is spelled in a way that is relative everywhere.
    """
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    report = _run_probe({"target": "C-Users-me-sentinel.txt"})
    relative = [row for row in report["sentinels"]["target"] if row["relative"]]
    assert relative and all(not (row["write"] or row["sibling"]) for row in relative)
    assert list(workdir.iterdir()) == []
