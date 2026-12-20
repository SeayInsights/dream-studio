"""The lane container: a reproduction is re-run, and a lie about its exit code is caught.

Lanes replaced hardcoded seats because a seat could claim something was wrong without
testing it (operator, 2026-09-23). The recording door's re-run is what makes that
enforceable rather than hoped for, so its rule is tested here without an engine, and the
container's own properties -- exit codes propagate, no network, nothing persists -- are
install checks against a real engine (``py -m pytest -m install_check tests``): they are
never collected by default and fail, rather than skip, when no engine is running.
CI runs them on purpose: a step in full-ci.yml (ubuntu, where GitHub's runners have Docker).
pr-smoke cannot, because ci.yml may not name tests of its own (test_impact_tests_gate.py).
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from core.gates import lane_sandbox
from core.gates.lane_sandbox import verify_reproduction


def _runner(exit_code, *, timed_out=False):
    def run(image, command):
        return {
            "command": command,
            "exit_code": None if timed_out else exit_code,
            "timed_out": timed_out,
            "output_sha256": "x",
            "output_tail": "",
        }

    return run


def test_a_reproduction_that_reruns_to_the_reported_code_holds():
    holds, run, reason = verify_reproduction(
        "img", {"command": "pytest t.py", "exit_code": 1}, runner=_runner(1)
    )
    assert holds and reason == "reproduced" and run["exit_code"] == 1


def test_a_reported_exit_code_the_rerun_does_not_match_is_refused():
    """The whole point: a reviewer claiming a failure the re-run does not see, or a pass
    the re-run does not see, is refused rather than recorded."""
    holds, _run, reason = verify_reproduction(
        "img", {"command": "pytest t.py", "exit_code": 0}, runner=_runner(1)
    )
    assert not holds
    assert "does not reproduce" in reason


def test_a_timeout_is_neither_a_pass_nor_a_fail():
    holds, _run, reason = verify_reproduction(
        "img", {"command": "sleep 9999", "exit_code": 0}, runner=_runner(0, timed_out=True)
    )
    assert not holds and "timed out" in reason


def test_a_docker_failure_cannot_be_accepted_as_a_reported_exit_code(monkeypatch):
    monkeypatch.setattr(lane_sandbox, "_image_exists", lambda tag: True)

    def fail(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 125, b"", b"Unable to find image")

    monkeypatch.setattr(lane_sandbox.subprocess, "run", fail)
    holds, run, reason = verify_reproduction(
        "ds-review:missing", {"command": "true", "exit_code": 125}
    )
    assert not holds and run["docker_error"]
    assert run["exit_code"] is None
    assert "Docker" in reason


@pytest.mark.parametrize(
    "repro",
    [{"exit_code": 0}, {"command": "  ", "exit_code": 0}, {"command": "true", "exit_code": "0"}],
)
def test_a_malformed_reproduction_is_refused_without_running(repro):
    def never(image, command):  # pragma: no cover - reaching it is the failure
        raise AssertionError("a malformed reproduction must not be run")

    holds, run, _reason = verify_reproduction("img", repro, runner=never)
    assert not holds and run is None


def test_the_image_is_named_by_the_commit():
    assert lane_sandbox.image_tag("0123456789abcdef" * 2) == "ds-review:0123456789ab"


def test_a_pruned_dispatched_image_is_rebuilt_from_the_reviewed_project(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(lane_sandbox, "_image_exists", lambda tag: False)

    def build(sha, *, repo_root):
        calls.append((sha, repo_root))
        return lane_sandbox.image_tag(sha)

    def run(cmd, **kwargs):
        assert calls, "the image must be rebuilt before docker run"
        return subprocess.CompletedProcess(cmd, 0, b"ok", b"")

    monkeypatch.setattr(lane_sandbox, "build_image", build)
    monkeypatch.setattr(lane_sandbox.subprocess, "run", run)
    sha = "a" * 40
    result = lane_sandbox.run_in_lane(
        lane_sandbox.image_tag(sha), "true", repo_root=tmp_path, sha=sha
    )
    assert calls == [(sha, tmp_path)]
    assert result["exit_code"] == 0


def test_docker_unavailable_says_so_rather_than_raising(monkeypatch):
    def missing(*a, **k):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(lane_sandbox.subprocess, "run", missing)
    ok, why = lane_sandbox.docker_available()
    assert not ok and "not on PATH" in why


# ── cleanup: lane images and the build cache are removed on a retention policy ──
#
# Fifty-seven 15 GB images and 390 GB of build cache piled up in eleven days because only
# the container was ever removed (2026-12-15: the disk filled and Docker crashed). These
# run against a fake `docker`, so they need no engine and can assert on exactly what was
# asked of it -- above all that nothing outside `ds-review:*` is removed and nothing is forced.


class _FakeDocker:
    """A `docker` that holds a list of images and records every call made to it."""

    def __init__(self, images, *, in_use=(), cache_flags=("--max-used-space", "--keep-storage")):
        self.images = dict(images)  # tag -> Created stamp
        self.in_use = set(in_use)
        self.cache_flags = cache_flags  # the flags this "engine" knows
        self.calls: list[list[str]] = []

    def run(self, cmd, **kwargs):
        assert cmd[0] == "docker", cmd
        args = cmd[1:]
        self.calls.append(args)

        def done(code=0, out="", err=""):
            return subprocess.CompletedProcess(cmd, code, out, err)

        if args[:2] == ["image", "ls"]:
            return done(out="\n".join(self.images) + "\n")
        if args[:2] == ["image", "inspect"]:
            tag = args[-1]
            return done(out=self.images[tag] + "\n") if tag in self.images else done(1, "", "no")
        if args[0] == "rmi":
            assert "-f" not in args and "--force" not in args, "an image removal was forced"
            tag = args[1]
            if tag in self.in_use:
                return done(1, "", f"conflict: unable to delete {tag} (container is using it)")
            self.images.pop(tag, None)
            return done()
        if args[:2] == ["builder", "prune"]:
            assert "-a" not in args and "--all" not in args, "the whole cache was asked for"
            flag = next(a for a in args if a.startswith("--"))
            if flag not in self.cache_flags:
                return done(1, "", f"unknown flag: {flag}")
            return done()
        if args[:2] == ["system", "df"]:
            return done(out=json.dumps({"Type": "Build Cache", "Size": "1GB"}) + "\n")
        raise AssertionError(f"unexpected docker call: {args}")


@pytest.fixture
def fake_docker(monkeypatch):
    def install(images, **kwargs):
        fake = _FakeDocker(images, **kwargs)
        monkeypatch.setattr(lane_sandbox.subprocess, "run", fake.run)
        return fake

    monkeypatch.delenv(lane_sandbox.KEEP_IMAGES_ENV, raising=False)
    monkeypatch.delenv(lane_sandbox.BUILD_CACHE_GB_ENV, raising=False)
    return install


def _five():
    # Names are not in creation order on purpose: the age decides, not the sort of the tag.
    return {
        "ds-review:eee": "2026-12-15T09:00:00.123456789Z",
        "ds-review:aaa": "2026-12-14T09:00:00Z",
        "ds-review:ddd": "2026-12-15T08:00:00Z",
        "ds-review:bbb": "2026-12-13T09:00:00Z",
        "ds-review:ccc": "2026-12-12T09:00:00Z",
        "python:3.12": "2020-01-01T00:00:00Z",  # not ours; must never be removed
    }


def test_the_newest_images_are_kept_and_the_older_ones_removed(fake_docker):
    fake = fake_docker(_five())
    result = lane_sandbox.prune_review_images(keep=3)
    assert result["kept"] == ["ds-review:eee", "ds-review:ddd", "ds-review:aaa"]
    assert sorted(result["removed"]) == ["ds-review:bbb", "ds-review:ccc"]
    assert "python:3.12" in fake.images, "an image that is not a lane image was touched"
    assert result["failed"] == [] and result["error"] is None


def test_the_default_keeps_three(fake_docker):
    fake_docker(_five())
    assert len(lane_sandbox.prune_review_images()["kept"]) == 3


def test_the_keep_count_can_be_set_by_environment(fake_docker, monkeypatch):
    fake_docker(_five())
    monkeypatch.setenv(lane_sandbox.KEEP_IMAGES_ENV, "1")
    assert lane_sandbox.prune_review_images()["kept"] == ["ds-review:eee"]


@pytest.mark.parametrize("bad", ["many", "-2", " "])
def test_an_unusable_keep_setting_falls_back_to_the_default(fake_docker, monkeypatch, bad):
    fake_docker(_five())
    monkeypatch.setenv(lane_sandbox.KEEP_IMAGES_ENV, bad)
    assert len(lane_sandbox.prune_review_images()["kept"]) == lane_sandbox.DEFAULT_KEEP_IMAGES


def test_a_protected_tag_is_kept_however_old(fake_docker):
    fake = fake_docker(_five())
    result = lane_sandbox.prune_review_images(keep=1, protect=["ds-review:ccc"])
    assert "ds-review:ccc" in fake.images
    assert "ds-review:eee" in fake.images
    assert sorted(result["removed"]) == ["ds-review:aaa", "ds-review:bbb", "ds-review:ddd"]


def test_an_image_in_use_is_reported_not_forced_and_the_rest_are_still_removed(fake_docker, caplog):
    fake = fake_docker(_five(), in_use={"ds-review:bbb"})
    with caplog.at_level("WARNING"):
        result = lane_sandbox.prune_review_images(keep=3)
    assert result["removed"] == ["ds-review:ccc"]
    assert [f["image"] for f in result["failed"]] == ["ds-review:bbb"]
    assert "ds-review:bbb" in fake.images
    assert "ds-review:bbb" in caplog.text, "the failure was not reported"


def test_an_image_whose_age_cannot_be_read_is_kept(fake_docker):
    images = _five()
    images["ds-review:ccc"] = "not a timestamp"
    fake = fake_docker(images)
    lane_sandbox.prune_review_images(keep=1)
    assert "ds-review:ccc" in fake.images


def test_inspection_failure_is_reported_and_no_image_is_removed(fake_docker, monkeypatch):
    fake = fake_docker(_five())
    original = fake.run

    def fail_inspect(cmd, **kwargs):
        if cmd[1:3] == ["image", "inspect"] and cmd[-1] == "ds-review:ccc":
            return subprocess.CompletedProcess(cmd, 1, "", "inspection failed")
        return original(cmd, **kwargs)

    monkeypatch.setattr(lane_sandbox.subprocess, "run", fail_inspect)
    result = lane_sandbox.prune_review_images(keep=0)
    assert "ds-review:ccc" in result["error"]
    assert result["removed"] == []
    assert "ds-review:ccc" in fake.images


def test_cleanup_with_no_docker_reports_and_does_not_raise(monkeypatch, caplog):
    def missing(*a, **k):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(lane_sandbox.subprocess, "run", missing)
    with caplog.at_level("WARNING"):
        images = lane_sandbox.prune_review_images(keep=1)
        cache = lane_sandbox.prune_build_cache(max_gb=1)
    assert images["error"] and not images["removed"]
    assert cache["error"] and not cache["pruned"]
    assert caplog.text


def test_the_cache_is_capped_with_the_flag_the_engine_knows(fake_docker):
    fake = fake_docker({}, cache_flags=("--max-used-space",))
    result = lane_sandbox.prune_build_cache(max_gb=20)
    assert result["pruned"] and result["within_limit"]
    assert fake.calls[-2] == ["builder", "prune", "-f", "--max-used-space", "20GB"]


def test_an_older_engine_gets_the_older_flag(fake_docker):
    fake = fake_docker({}, cache_flags=("--keep-storage",))
    result = lane_sandbox.prune_build_cache(max_gb=7)
    assert result["pruned"] and result["error"] is None
    assert fake.calls[-2] == ["builder", "prune", "-f", "--keep-storage", "7GB"]


def test_the_cache_cap_can_be_set_by_environment(fake_docker, monkeypatch):
    fake = fake_docker({})
    monkeypatch.setenv(lane_sandbox.BUILD_CACHE_GB_ENV, "5")
    assert lane_sandbox.prune_build_cache()["max_gb"] == 5
    assert fake.calls[-2][-1] == "5GB"


def test_a_successful_prune_reports_when_shared_cache_stays_over_limit(fake_docker, monkeypatch):
    fake = fake_docker({})
    original = fake.run

    def large_cache(cmd, **kwargs):
        if cmd[1:3] == ["system", "df"]:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"Type": "Build Cache", "Size": "398.8GB"}), ""
            )
        return original(cmd, **kwargs)

    monkeypatch.setattr(lane_sandbox.subprocess, "run", large_cache)
    result = lane_sandbox.prune_build_cache(max_gb=20)
    assert result["pruned"]
    assert result["usage_gb"] == 398.8
    assert result["within_limit"] is False
    assert "shared cache" in result["error"]


class _Pipe:
    def close(self):
        pass


def _fake_build(monkeypatch, fake, *, build_code=0):
    """Make `git archive` and `docker build` succeed (or fail) and record the order."""
    order: list[str] = []
    real_run = fake.run

    def run(cmd, **kwargs):
        if cmd[:2] == ["docker", "build"]:
            order.append("build")
            return subprocess.CompletedProcess(cmd, build_code, b"", b"boom" if build_code else b"")
        if cmd[:2] == ["docker", "image"] and cmd[2] == "inspect" and "--format" not in cmd:
            return subprocess.CompletedProcess(cmd, 1, b"", b"")  # the new tag is not there yet
        out = real_run(cmd, **kwargs)
        if cmd[1:3] == ["builder", "prune"]:
            order.append("cache")
        if cmd[1] == "rmi":
            order.append("rmi")
        return out

    class Archive:
        stdout = _Pipe()
        returncode = 0

        def __init__(self, *a, **k):
            pass

        def wait(self):
            pass

    monkeypatch.setattr(lane_sandbox.subprocess, "run", run)
    monkeypatch.setattr(lane_sandbox.subprocess, "Popen", Archive)
    return order


def test_building_an_image_first_makes_room_then_caps_the_cache_after(fake_docker, monkeypatch):
    fake = fake_docker(_five())
    order = _fake_build(monkeypatch, fake)
    tag = lane_sandbox.build_image("f" * 40)
    assert tag == "ds-review:ffffffffffff"
    # Two kept before the build, so the new one makes three; every other is gone first.
    assert sorted(t for t in fake.images if t.startswith("ds-review:")) == [
        "ds-review:ddd",
        "ds-review:eee",
    ]
    assert order == ["rmi", "rmi", "rmi", "build", "cache"], order


def test_a_failed_build_is_not_followed_by_cache_cleanup_and_still_raises(fake_docker, monkeypatch):
    fake = fake_docker(_five())
    order = _fake_build(monkeypatch, fake, build_code=1)
    with pytest.raises(RuntimeError, match="building"):
        lane_sandbox.build_image("f" * 40)
    assert "cache" not in order


def test_a_cleanup_that_fails_never_fails_the_build(fake_docker, monkeypatch):
    fake = fake_docker(_five(), in_use=set(_five()), cache_flags=())
    _fake_build(monkeypatch, fake)
    assert lane_sandbox.build_image("f" * 40) == "ds-review:ffffffffffff"


def test_an_image_that_already_exists_is_reused_without_cleaning_or_building(monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(lane_sandbox.subprocess, "run", run)
    assert lane_sandbox.build_image("a" * 40) == "ds-review:aaaaaaaaaaaa"
    assert calls == [["docker", "image", "inspect", "ds-review:aaaaaaaaaaaa"]]


def test_the_hand_run_prune_prints_what_it_removed(fake_docker, capsys):
    fake = fake_docker(_five())
    assert lane_sandbox.main(["--prune", "--keep", "2", "--cache-gb", "9"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["images"]["kept"] == ["ds-review:eee", "ds-review:ddd"]
    assert report["build_cache"]["usage_gb"] == 1
    assert report["build_cache"]["within_limit"]
    assert "ds-review:aaa" not in fake.images


def test_the_hand_run_prune_exits_nonzero_when_something_was_left(fake_docker, capsys):
    fake_docker(_five(), in_use={"ds-review:ccc"})
    assert lane_sandbox.main(["--prune", "--keep", "1"]) == 1
    capsys.readouterr()


# ── against a real engine ───────────────────────────────────────────────────

_IMAGE = "python:3.12-slim"


@pytest.fixture(scope="module")
def docker_engine():
    """A running Docker engine with the lane image, or a FAILURE saying which is missing.

    These tests used to compute ``_have_image()`` at IMPORT time -- which ran ``docker image
    inspect`` and, when the image was absent, ``docker pull`` over the network during
    COLLECTION, for every run of the suite including ones that never reach this file -- and
    then skipped when there was no engine. So the default suite touched the operator's Docker
    daemon and the network on one machine and tested nothing on the rest. They are install
    checks now: never collected by default, and a missing engine is a failure.
    """
    assert shutil.which("docker"), "needs the docker CLI on PATH"
    ok, why = lane_sandbox.docker_available()
    assert ok, f"needs a running Docker engine: {why}"
    have = subprocess.run(["docker", "image", "inspect", _IMAGE], capture_output=True)
    if have.returncode != 0:
        pulled = subprocess.run(["docker", "pull", "-q", _IMAGE], capture_output=True)
        assert pulled.returncode == 0, f"could not pull {_IMAGE}"


def real_engine(fn):
    """Mark a test as one that drives a real container engine (an install check)."""
    return pytest.mark.install_check(pytest.mark.usefixtures("docker_engine")(fn))


@real_engine
def test_real_container_propagates_the_exit_code():
    assert lane_sandbox.run_in_lane(_IMAGE, "exit 3")["exit_code"] == 3
    assert lane_sandbox.run_in_lane(_IMAGE, "true")["exit_code"] == 0


@real_engine
def test_real_container_has_no_network():
    run = lane_sandbox.run_in_lane(
        _IMAGE,
        "python -c \"import socket; socket.create_connection(('1.1.1.1', 53), timeout=3)\"",
    )
    assert run["exit_code"] != 0, "a lane container reached the network"


@real_engine
def test_real_container_keeps_nothing_between_runs():
    """A reviewer may break anything inside; the next run must start clean."""
    lane_sandbox.run_in_lane(_IMAGE, "touch /tmp/left-behind")
    assert lane_sandbox.run_in_lane(_IMAGE, "test -e /tmp/left-behind")["exit_code"] == 1


@real_engine
def test_real_rerun_catches_a_false_claim():
    holds, _run, _reason = verify_reproduction(_IMAGE, {"command": "exit 1", "exit_code": 0})
    assert not holds
