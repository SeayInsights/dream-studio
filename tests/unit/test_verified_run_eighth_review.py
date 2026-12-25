"""Regression tests for the defects the eighth independent review reproduced (F1-F7) and the test-quality gaps it found.

Each test fails when the fix it covers is taken out; the mutation run that checked that is recorded in
docs/verified-runs/verification-status.md.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from core.verified_runs import approvals as approvals_module
from core.verified_runs import owner as owner_module
from core.verified_runs.approvals import OwnerApprovals
from core.verified_runs.check_runner import run_check
from core.verified_runs.evidence import EvidenceStore, EvidenceWriteError, _append_lock
from core.verified_runs.filelock import exclusive
from core.verified_runs.isolation import IsolationError, capture, create_run_workspace
from core.verified_runs.owner import OwnerActionRefused
from core.verified_runs.protected_checks import IsolationUnavailable
from core.verified_runs.provider_container import _import_output
from core.verified_runs.session import check_spec
from integrations.mcp import auth
from integrations.run_api.app import build_app
from interfaces.cli.commands import verified_run as cmd
from tests.unit.test_verified_run_cli import parse
from tests.unit.test_verified_run_fifth_review import _rewrite
from tests.unit.test_verified_run_fifth_review import run as run_fifth
from tests.unit.test_verified_run_fourth_review import git, make_target

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def _tree(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


# ---- F1: a second name for a protected folder ---------------------------------------------------------------------


def test_provider_output_the_file_system_maps_onto_git_is_refused_before_anything_is_written(
    tmp_path, monkeypatch
):
    """F1: on Windows ``GIT~1`` is ``.git``; the archive was checked for the literal name only."""
    clone = _tree(tmp_path / "clone", {".git/config": "ORIGINAL", "app.py": "x = 1\n"})
    out = _tree(tmp_path / "out", {"GIT~1/config": "PLANTED", "app.py": "x = 2\n", "new.py": "y"})
    real = os.path.realpath
    with monkeypatch.context() as patched:
        patched.setattr(
            os.path, "realpath", lambda p, *a, **k: real(str(p).replace("GIT~1", ".git"), *a, **k)
        )
        with pytest.raises(IsolationUnavailable, match="protected run state"):
            _import_output(out, clone)
    assert (clone / ".git" / "config").read_text(encoding="utf-8") == "ORIGINAL"
    # Refused before any write: the ordinary files in the same output were not copied either.
    assert (clone / "app.py").read_text(encoding="utf-8") == "x = 1\n"
    assert not (clone / "new.py").exists()


def test_output_the_file_system_takes_outside_the_clone_is_refused_before_anything_is_written(
    tmp_path, monkeypatch
):
    """A link or junction in the clone that leads out of it: the realpath is outside, so nothing is imported."""
    clone = _tree(tmp_path / "clone", {".git/config": "ORIGINAL", "app.py": "x = 1\n"})
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    out = _tree(tmp_path / "out", {"portal/stolen.txt": "PLANTED", "app.py": "x = 2\n"})
    real = os.path.realpath

    def through_the_portal(path, *args, **kwargs):
        text = str(path)
        marker = os.sep + "portal"
        if marker in text:
            tail = text.split(marker, 1)[1]
            return real(str(elsewhere) + tail, *args, **kwargs)
        return real(path, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(os.path, "realpath", through_the_portal)
        with pytest.raises(IsolationUnavailable, match="protected run state"):
            _import_output(out, clone)
    assert not (elsewhere / "stolen.txt").exists()
    assert (clone / "app.py").read_text(encoding="utf-8") == "x = 1\n"


def test_a_short_name_for_git_on_a_real_windows_volume_is_refused(tmp_path):
    clone = _tree(tmp_path / "clone", {".git/config": "ORIGINAL"})
    alias = clone / "GIT~1"
    if not alias.exists() or not alias.samefile(clone / ".git"):
        pytest.skip("this file system gives no 8.3 short name to .git")
    out = _tree(tmp_path / "out", {"GIT~1/config": "PLANTED", "GIT~1/info/attributes": "* -text"})
    with pytest.raises(IsolationUnavailable, match="protected run state"):
        _import_output(out, clone)
    assert (clone / ".git" / "config").read_text(encoding="utf-8") == "ORIGINAL"
    assert not (clone / ".git" / "info" / "attributes").exists()


def test_a_literal_git_folder_in_provider_output_is_refused_by_the_import_itself(tmp_path):
    clone = _tree(tmp_path / "clone", {".git/config": "ORIGINAL"})
    out = _tree(tmp_path / "out", {".git/config": "PLANTED", ".claude/settings.json": "{}"})
    with pytest.raises(IsolationUnavailable, match="protected run state"):
        _import_output(out, clone)
    assert (clone / ".git" / "config").read_text(encoding="utf-8") == "ORIGINAL"


def test_an_import_leaves_the_clones_git_and_settings_alone_and_still_syncs_the_rest(tmp_path):
    """The deletion pass must skip protected names too: they are not in the provider's output, by design."""
    clone = _tree(
        tmp_path / "clone",
        {".git/config": "KEEP", ".claude/settings.json": "KEEP", "old.py": "gone", "a/b.py": "old"},
    )
    out = _tree(tmp_path / "out", {"a/b.py": "new", "c.py": "added"})
    _import_output(out, clone)
    assert (clone / ".git" / "config").read_text(encoding="utf-8") == "KEEP"
    assert (clone / ".claude" / "settings.json").read_text(encoding="utf-8") == "KEEP"
    assert not (clone / "old.py").exists()
    assert (clone / "a" / "b.py").read_text(encoding="utf-8") == "new"
    assert (clone / "c.py").read_text(encoding="utf-8") == "added"


# ---- F2: a record that does not verify is not a successful read -----------------------------------------------------


def _write_record(home: Path, run_id: str = "r1") -> Path:
    path = home / "records" / run_id / "evidence.jsonl"
    store = EvidenceStore(path)
    store.append("request", {"request": "x", "target_repo": "r", "target_branch": "main"})
    store.append("note", {"n": 1})
    return path


def _tamper(path: Path) -> None:
    path.write_text(
        path.read_text(encoding="utf-8").replace('"request":"x"', '"request":"EVIL"'),
        encoding="utf-8",
    )


def test_show_exits_3_on_a_tampered_record_and_says_so(tmp_path, capsys):
    home = tmp_path / "home"
    _tamper(_write_record(home))
    status = cmd.dispatch(parse("show", "r1", "--runs-home", str(home)))
    assert status == 3
    assert "TAMPERED" in capsys.readouterr().out


def test_show_json_for_a_tampered_record_is_an_error_with_no_run_data(tmp_path, capsys):
    home = tmp_path / "home"
    _tamper(_write_record(home))
    status = cmd.dispatch(parse("show", "r1", "--runs-home", str(home), "--json"))
    answer = json.loads(capsys.readouterr().out)
    assert status == 3 and answer["ok"] is False and answer["data"] is None
    assert answer["error"]["code"] == "evidence_tampered"


def test_show_of_an_intact_record_still_succeeds(tmp_path, capsys):
    home = tmp_path / "home"
    _write_record(home)
    assert cmd.dispatch(parse("show", "r1", "--runs-home", str(home), "--json")) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def _a_check_that_is_a_string(entry):
    if entry["kind"] == "check":
        entry["payload"] = "x"


def test_show_exits_1_for_a_record_that_verifies_but_is_not_one_studio_wrote(tmp_path, capsys):
    _target, home, _ = run_fifth(tmp_path, registry=True)
    _rewrite(home, _a_check_that_is_a_string, rechain=True)
    status = cmd.dispatch(parse("show", "r1", "--runs-home", str(home), "--json"))
    answer = json.loads(capsys.readouterr().out)
    assert status == 1 and answer["error"]["code"] == "record_unreadable"


def test_list_json_is_an_error_naming_the_bad_records_and_exits_3_when_any_does_not_verify(
    tmp_path, capsys
):
    home = tmp_path / "home"
    _write_record(home, "good")
    _tamper(_write_record(home, "bad"))
    status = cmd.dispatch(parse("list", "--runs-home", str(home), "--json"))
    answer = json.loads(capsys.readouterr().out)
    assert status == 3 and answer["ok"] is False and answer["data"] is None
    assert answer["error"]["code"] == "records_do_not_verify"
    assert (
        "bad is tampered" in answer["error"]["message"] and "good" not in answer["error"]["message"]
    )


def test_list_text_still_shows_every_row_and_exits_3_when_any_record_does_not_verify(
    tmp_path, capsys
):
    home = tmp_path / "home"
    _write_record(home, "good")
    _tamper(_write_record(home, "bad"))
    status = cmd.dispatch(parse("list", "--runs-home", str(home)))
    out = capsys.readouterr().out
    assert status == 3 and "good  record incomplete" in out and "bad  record tampered" in out


@pytest.mark.parametrize("tampered_id", ["a-tampered", "z-tampered"])
def test_list_exits_3_when_a_tampered_and_an_unreadable_record_are_both_present_in_either_order(
    tmp_path, capsys, tampered_id
):
    """Tampered outranks unreadable: the worse answer wins whichever record the listing reaches last."""
    _target, home, _ = run_fifth(tmp_path, registry=True)
    _rewrite(home, _a_check_that_is_a_string, rechain=True)  # r1 verifies but is misshaped
    _tamper(_write_record(home, tampered_id))
    status = cmd.dispatch(parse("list", "--runs-home", str(home)))
    out = capsys.readouterr().out
    assert status == 3 and "unreadable" in out and f"{tampered_id}  record tampered" in out


def test_list_of_intact_records_exits_0(tmp_path, capsys):
    home = tmp_path / "home"
    _write_record(home)
    assert cmd.dispatch(parse("list", "--runs-home", str(home))) == 0
    capsys.readouterr()


def _client(tmp_path: Path):
    studio = tmp_path / "studio"
    token, _ = auth.ensure_token(studio)
    return (
        TestClient(build_app(dream_studio_home=studio), raise_server_exceptions=False),
        {"Authorization": f"Bearer {token}"},
        studio / "verified-runs",
    )


def test_http_show_of_a_tampered_record_is_a_409_error_not_a_success(tmp_path):
    client, headers, runs = _client(tmp_path)
    _tamper(_write_record(runs))
    response = client.get("/api/v1/runs/r1", headers=headers)
    body = response.json()
    assert response.status_code == 409 and body["ok"] is False and body["data"] is None
    assert body["error"]["code"] == "evidence_tampered"


def test_http_show_of_an_intact_record_is_still_a_success(tmp_path):
    client, headers, runs = _client(tmp_path)
    _write_record(runs)
    response = client.get("/api/v1/runs/r1", headers=headers)
    assert response.status_code == 200 and response.json()["ok"] is True


# ---- F3: the first owner key ------------------------------------------------------------------------------------


def test_an_issuer_that_finds_the_owner_key_still_being_written_waits_for_it(tmp_path):
    """F3: the file was replaced under the writer, so the first approval was signed with a key no longer on disk."""
    home = tmp_path / "home"
    home.mkdir()
    key_path = home / approvals_module.KEY_FILE
    # Another issuer has created the key file and not yet written it.
    binary = getattr(
        os, "O_BINARY", 0
    )  # without it Windows turns a 0x0a byte of the random key into 0x0d 0x0a
    fd = os.open(str(key_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY | binary, 0o600)
    written = secrets.token_bytes(32)

    def finish() -> None:
        time.sleep(0.4)
        os.write(fd, written)
        os.close(fd)

    writer = threading.Thread(target=finish)
    writer.start()
    approval = OwnerApprovals(home).approve({"run": "r1"})
    writer.join()
    assert key_path.read_bytes() == written
    assert OwnerApprovals(home).verify(approval, {"run": "r1"})


def test_an_owner_key_that_stays_short_is_replaced_whole_and_atomically(tmp_path, monkeypatch):
    monkeypatch.setattr(approvals_module, "_KEY_WAITS", 2)
    monkeypatch.setattr(approvals_module, "_KEY_WAIT_S", 0.01)
    home = tmp_path / "home"
    home.mkdir()
    (home / approvals_module.KEY_FILE).write_bytes(b"abc")
    approval = OwnerApprovals(home).approve({"run": "r1"})
    assert len((home / approvals_module.KEY_FILE).read_bytes()) == 32
    assert OwnerApprovals(home).verify(approval, {"run": "r1"})
    assert [p.name for p in home.iterdir()] == [approvals_module.KEY_FILE]


_ISSUER = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from core.verified_runs.approvals import OwnerApprovals
home, start, who = Path(sys.argv[2]), float(sys.argv[3]), sys.argv[4]
time.sleep(max(0.0, start - time.time()))
a = OwnerApprovals(home).approve({"run": who})
print(a.subject_hash, a.issued_at, a.mac)
"""


def test_approvals_issued_by_several_processes_on_a_fresh_home_all_verify_afterwards(tmp_path):
    """F3, the real race: 14 of 15 trials lost at least one approval before the fix."""
    from core.verified_runs.approvals import OwnerApproval

    for trial in range(4):
        home = tmp_path / f"home{trial}"
        start = time.time() + 1.5
        procs = [
            subprocess.Popen(
                [sys.executable, "-I", "-c", _ISSUER, str(ROOT), str(home), str(start), str(k)],
                stdout=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            for k in range(6)
        ]
        issued = [p.communicate()[0].split() for p in procs]
        assert all(len(parts) == 3 for parts in issued), issued
        owner = OwnerApprovals(home)
        valid = [
            owner.verify(OwnerApproval(*parts), {"run": str(k)}) for k, parts in enumerate(issued)
        ]
        assert all(
            valid
        ), f"trial {trial}: {sum(valid)}/6 approvals issued at once verify afterwards"


def test_owner_verify_rejects_a_forged_mac_when_the_owner_has_a_key(tmp_path):
    """The mac check is the only barrier here: the subject is right and a key exists."""
    from core.verified_runs.approvals import OwnerApproval

    owner = OwnerApprovals(tmp_path / "owner")
    real = owner.approve({"gate": "duplicates", "run": "r1"})
    forged = OwnerApproval(real.subject_hash, real.issued_at, "0" * 64)
    assert owner.verify(real, {"gate": "duplicates", "run": "r1"})
    assert not owner.verify(forged, {"gate": "duplicates", "run": "r1"})


def test_owner_verify_rejects_an_approval_issued_for_another_subject(tmp_path):
    owner = OwnerApprovals(tmp_path / "owner")
    elsewhere = owner.approve({"gate": "duplicates", "run": "r2"})
    assert not owner.verify(elsewhere, {"gate": "duplicates", "run": "r1"})


# ---- F4: a lock held by a process that is still running is never taken ------------------------------------------

_HOLDER = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from core.verified_runs.filelock import exclusive
with exclusive(Path(sys.argv[2]), 30, RuntimeError):
    print("held", flush=True)
    sys.stdin.read()
"""


def _hold(lock: Path) -> subprocess.Popen:
    holder = subprocess.Popen(
        [sys.executable, "-I", "-c", _HOLDER, str(ROOT), str(lock)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert holder.stdout.readline().strip() == "held"
    return holder


def _release(holder: subprocess.Popen) -> None:
    holder.stdin.close()
    holder.wait(10)
    holder.stdout.close()


def _long_ago(lock: Path) -> None:
    """The old locks called a file older than a minute dead; make this one look an hour old."""
    old = time.time() - 3600
    os.utime(lock, (old, old))


def test_an_owner_lock_held_by_a_running_process_is_not_taken_however_old_the_file_looks(tmp_path):
    lock = owner_module._approvals_file(tmp_path, "r1").with_suffix(".lock")
    holder = _hold(lock)
    try:
        _long_ago(lock)
        with pytest.raises(OwnerActionRefused, match="owner command for run r1 cannot go on"):
            with owner_module._approvals_lock(tmp_path, "r1", wait_s=1):
                pytest.fail("the lock was taken from a process that is still running")
    finally:
        _release(holder)
    with owner_module._approvals_lock(tmp_path, "r1", wait_s=5):
        pass


def test_a_record_append_lock_held_by_a_running_process_is_not_taken_however_old_the_file_looks(
    tmp_path,
):
    path = tmp_path / "records" / "r1" / "evidence.jsonl"
    lock = path.with_name(path.name + ".lock")
    holder = _hold(lock)
    try:
        _long_ago(lock)
        with pytest.raises(EvidenceWriteError, match="cannot be appended to"):
            with _append_lock(path, wait_s=1):
                pytest.fail("the lock was taken from a process that is still running")
    finally:
        _release(holder)
    with _append_lock(path, wait_s=5):
        pass


def test_a_lock_whose_holder_died_is_free_at_once_with_no_age_to_wait_out(tmp_path):
    lock = owner_module._approvals_file(tmp_path, "r1").with_suffix(".lock")
    holder = _hold(lock)
    holder.kill()
    holder.wait(10)
    holder.stdin.close()
    holder.stdout.close()
    started = time.monotonic()
    with owner_module._approvals_lock(tmp_path, "r1", wait_s=10):
        pass
    assert time.monotonic() - started < 5


def test_a_lock_whose_name_the_file_system_cannot_hold_is_a_refusal_not_a_traceback(tmp_path):
    """Not a permission problem: the open fails for another reason, and the caller still gets its own refusal."""
    with pytest.raises(OwnerActionRefused, match="cannot open"):
        with exclusive(
            tmp_path / ("x" * 400 + ".lock"), 1, lambda why: OwnerActionRefused(f"refused: {why}")
        ):
            pytest.fail("a lock was taken on a name no file system holds")


def test_a_lock_that_cannot_be_opened_is_a_refusal_not_a_traceback(tmp_path):
    lock = owner_module._approvals_file(tmp_path, "r1").with_suffix(".lock")
    lock.mkdir(parents=True)  # a folder where the lock file belongs
    with pytest.raises(OwnerActionRefused, match="cannot open"):
        with owner_module._approvals_lock(tmp_path, "r1", wait_s=1):
            pytest.fail("a folder was taken for a lock")


# ---- F5: a bearer token that is not ASCII --------------------------------------------------------------------------


def test_a_non_ascii_bearer_token_is_unauthorized_not_a_server_error(tmp_path):
    client, headers, _ = _client(tmp_path)
    assert client.get("/api/v1/runs", headers=headers).status_code == 200
    answer = client.get(
        "/api/v1/runs", headers={"Authorization": "Bearer \u00e9\u00e9".encode("latin-1")}
    )
    assert answer.status_code == 401 and answer.json()["error"]["code"] == "unauthorized"


def test_authenticate_answers_none_for_a_non_ascii_token_with_a_root_token_on_file(tmp_path):
    auth.ensure_token(tmp_path)
    assert auth.authenticate("Bearer \u00e9\u00e9", dream_studio_home=tmp_path) is None
    assert auth.authenticate("Bearer \ud800", dream_studio_home=tmp_path) is None


def test_the_right_token_is_still_accepted_after_the_bytes_change(tmp_path):
    token, _ = auth.ensure_token(tmp_path)
    found = auth.authenticate(f"Bearer {token}", dream_studio_home=tmp_path)
    assert found is not None and found.name == "operator"


# ---- F6: the run list says when it stops --------------------------------------------------------------------------


def _many_records(runs: Path, count: int) -> None:
    for index in range(count):
        path = runs / "records" / f"run{index:03d}" / "evidence.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("", encoding="utf-8")


def test_the_run_list_reports_where_the_next_page_starts_and_reaches_every_run(tmp_path):
    client, headers, runs = _client(tmp_path)
    _many_records(runs, 5)
    seen, cursor = [], 0
    while cursor is not None:
        body = client.get(f"/api/v1/runs?limit=2&cursor={cursor}", headers=headers).json()
        assert body["meta"]["total"] == 5
        seen += [row["run_id"] for row in body["data"]]
        cursor = body["meta"]["next_cursor"]
    assert seen == [f"run{i:03d}" for i in range(5)]


def test_a_list_longer_than_the_default_page_is_marked_truncated_not_silently_cut(tmp_path):
    client, headers, runs = _client(tmp_path)
    _many_records(runs, 106)
    body = client.get("/api/v1/runs", headers=headers).json()
    assert len(body["data"]) == 100 and body["meta"] == {
        "total": 106,
        "cursor": 0,
        "next_cursor": 100,
    }
    rest = client.get("/api/v1/runs?cursor=100", headers=headers).json()
    assert len(rest["data"]) == 6 and rest["meta"]["next_cursor"] is None


@pytest.mark.parametrize("query", ["cursor=-1", "limit=0", "limit=1001"])
def test_a_page_outside_the_range_is_refused(tmp_path, query):
    client, headers, _ = _client(tmp_path)
    assert client.get(f"/api/v1/runs?{query}", headers=headers).status_code == 422


# ---- F7: one command is one check, from either door ----------------------------------------------------------------


def test_a_pytest_check_is_built_the_same_way_whoever_asks():
    spec = check_spec("unit", ["pytest", "-qq", "tests/x.py"], "pytest -qq tests/x.py")
    assert spec.argv[:3] == (sys.executable, "-m", "pytest") and "-qq" not in spec.argv
    assert "-q" in spec.argv and "tests/x.py" in spec.argv
    assert check_spec("lint", ["ruff", "check"]).argv == ("ruff", "check")
    assert cmd.parse_check("unit=pytest -qq tests/x.py").argv == spec.argv


def test_the_http_start_builds_its_checks_with_the_shared_builder_and_passes_the_branch(
    tmp_path, monkeypatch
):
    seen = {}

    def stop(repo, home, spec, adapter, **kwargs):
        seen["spec"] = spec
        raise IsolationError("stopped by the test")

    monkeypatch.setattr("core.verified_runs.session.run_verified_task", stop)
    client, headers, _ = _client(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    body = {
        "repo": str(repo),
        "request": "x",
        "provider": "claude",
        "model": "sonnet",
        "criteria": ["it works"],
        "checks": [{"id": "unit", "argv": ["pytest", "-qq", "tests/x.py"]}],
        "branch": "dev",
    }
    answer = client.post("/api/v1/runs", headers=headers, json=body)
    assert answer.status_code == 409 and answer.json()["error"]["code"] == "workspace_unavailable"
    spec = seen["spec"]
    assert spec.checks[0].argv == check_spec("unit", ["pytest", "-qq", "tests/x.py"]).argv
    assert spec.target_branch == "dev"


def test_the_http_start_refuses_a_blank_branch(tmp_path):
    client, headers, _ = _client(tmp_path)
    body = {
        "repo": str(tmp_path),
        "request": "x",
        "provider": "claude",
        "model": "sonnet",
        "criteria": ["it works"],
        "branch": " ",
    }
    answer = client.post("/api/v1/runs", headers=headers, json=body)
    assert answer.status_code == 422 and "branch" in answer.json()["error"]["message"]


# ---- row 35: in a managed run a check runs on a copy ----------------------------------------------------------------


def test_a_managed_check_that_edits_its_files_edits_a_copy_and_leaves_the_checked_tree_alone(
    tmp_path,
):
    """The edit-detection test cited elsewhere runs the check in place; a managed check never does."""
    target = make_target(tmp_path)
    workspace = create_run_workspace(target, tmp_path / "runs", "r1", "main")
    captured = capture(workspace)
    edit = [sys.executable, "-c", "open('README.md', 'a').write('# changed by the check\\n')"]
    result = run_check(workspace.path, edit, "c1", captured.tree_hash, isolated=True)
    assert result["isolation"] != "none"
    assert (workspace.path / "README.md").read_text(encoding="utf-8") == "x\n"
    assert git(workspace.path, "rev-parse", "HEAD^{tree}") == captured.tree_hash
    assert result["tree_modified"] == []
