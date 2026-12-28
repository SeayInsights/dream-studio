"""Isolation and promotion control for a Studio-managed run (work order ee9f8328).

Every test builds its own temporary git repository and ignores the machine's git configuration.
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
import subprocess
from pathlib import Path

import pytest

from core.verified_runs import isolation
from core.verified_runs.isolation import (
    IsolationError,
    PromotionRefused,
    PromotionRequest,
    capture,
    containment_report,
    create_run_workspace,
    promote,
    remove_workspace,
    workspace_disk_use,
)

IDENT = ["-c", "user.name=t", "-c", "user.email=t@t"]


def git(cwd: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and result.returncode != 0:
        raise AssertionError(f"git {args} failed: {result.stderr}")
    return result.stdout.strip() if check else result.stdout.strip() + result.stderr.strip()


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


@pytest.fixture
def target(tmp_path: Path) -> Path:
    """A repository with `main` (not checked out) and `dev` (checked out), each with one commit."""
    repo = tmp_path / "target"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, *IDENT, "commit", "-q", "-m", "base")
    git(repo, "checkout", "-q", "-b", "dev")
    return repo


@pytest.fixture
def runs(tmp_path: Path) -> Path:
    return tmp_path / "runs"


def _copy_objects(src: Path, dst: Path) -> None:
    """Stands in for the reflink on a machine whose file system cannot: independent files, the way a reflink makes them."""
    for root, _dirs, files in os.walk(src):
        target_dir = dst / Path(root).relative_to(src)
        target_dir.mkdir(exist_ok=True)
        for name in files:
            shutil.copy2(Path(root, name), target_dir / name)


@pytest.fixture(params=["clone", "reflink"])
def method(request, monkeypatch) -> str:
    """How the run workspace is built. "reflink" runs the fast path with an independent-copy stand-in for the reflink."""
    if request.param == "reflink":
        monkeypatch.setattr(isolation, "reflink_tree", _copy_objects)
    return request.param


def make_ws(target: Path, runs: Path, method: str, run_id: str = "r1"):
    ws = create_run_workspace(
        target, runs, run_id, target_branch="main", fast_clone=method == "reflink"
    )
    assert ws.clone_method == method  # the fast path ran, or did not, as asked
    return ws


def verdict(cap, outcome: str = "PASS") -> PromotionRequest:
    return PromotionRequest(outcome=outcome, tree_hash=cap.tree_hash)


def edit_and_capture(ws, text: str = "def add(a, b):\n    return a + b + 0\n"):
    (ws.path / "app.py").write_text(text, encoding="utf-8")
    return capture(ws)


def test_isolation_a_worktree_can_move_the_target_branch(target: Path, tmp_path: Path):
    """The reason the design is a clone: from inside a worktree the target's own branch can be rewritten."""
    base = git(target, "rev-parse", "main")
    git(target, *IDENT, "commit", "-q", "--allow-empty", "-m", "other", "--no-verify")
    other = git(target, "rev-parse", "HEAD")
    assert base != other
    wt = tmp_path / "wt"
    git(target, "worktree", "add", "-q", "-b", "wt-branch", str(wt))
    git(wt, "branch", "-f", "main", other)
    assert git(target, "rev-parse", "main") == other


def test_isolation_own_repository_has_no_path_back_to_the_target(
    target: Path, runs: Path, method: str
):
    ws = make_ws(target, runs, method)
    assert ws.path.parent == runs.resolve()
    assert ws.base_commit == git(target, "rev-parse", "main")
    assert git(ws.path, "remote") == ""
    common = Path(git(ws.path, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    assert ws.path.resolve() in common.parents
    assert target.resolve() not in common.parents
    assert git(ws.path, "branch", "--show-current") == ws.run_branch


def test_isolation_own_repository_refuses_a_runs_folder_inside_the_target(target: Path):
    with pytest.raises(IsolationError, match="outside the target"):
        create_run_workspace(target, target / "runs", "r1", target_branch="main")


def test_isolation_own_repository_refuses_an_existing_workspace(target: Path, runs: Path):
    create_run_workspace(target, runs, "r1", target_branch="main")
    with pytest.raises(IsolationError, match="workspace already exists:"):
        create_run_workspace(target, runs, "r1", target_branch="main")
    (runs / "empty").mkdir()  # git would clone into an empty folder; a run id is never reused
    with pytest.raises(IsolationError, match="workspace already exists:"):
        create_run_workspace(target, runs, "empty", target_branch="main")


def test_isolation_provider_cannot_move_target_from_inside_the_workspace(
    target: Path, runs: Path, method: str
):
    ws = make_ws(target, runs, method)
    before = git(target, "rev-parse", "main")
    cap = edit_and_capture(ws)
    git(ws.path, "branch", "-f", "main", cap.commit)  # what a provider with a shell would try
    git(ws.path, "reset", "-q", "--hard", cap.commit)
    push = subprocess.run(
        ["git", "push", "origin", "HEAD:main"],
        cwd=str(ws.path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert push.returncode != 0  # no remote named origin: there is no configured path back
    assert git(target, "rev-parse", "main") == before


def test_isolation_provider_cannot_move_target_without_being_detected_by_promotion(
    target: Path, runs: Path, method: str
):
    """A provider that knows the target's path can push to it. Isolation cannot stop that; promotion notices."""
    ws = make_ws(target, runs, method)
    cap = edit_and_capture(ws)
    git(ws.path, "push", "-q", str(target), f"{cap.commit}:refs/heads/main")  # the attack
    assert git(target, "rev-parse", "main") == cap.commit
    with pytest.raises(PromotionRefused, match="moved during the run"):
        promote(ws, cap, verdict(cap))
    assert git(target, "rev-parse", "main") == cap.commit  # not overwritten, not hidden


@pytest.mark.parametrize("outcome", ["FAIL", "UNVERIFIED", "", "pass", "PASS "])
def test_isolation_promotion_binding_refuses_a_verdict_that_does_not_allow_it(
    target: Path, runs: Path, outcome: str
):
    ws = create_run_workspace(target, runs, "r1", target_branch="main")
    cap = edit_and_capture(ws)
    before = git(target, "rev-parse", "main")
    with pytest.raises(PromotionRefused, match="does not allow promotion"):
        promote(ws, cap, PromotionRequest(outcome=outcome, tree_hash=cap.tree_hash))
    assert git(target, "rev-parse", "main") == before


def test_isolation_promotion_binding_refuses_a_tree_that_changed_after_the_check(
    target: Path, runs: Path
):
    ws = create_run_workspace(target, runs, "r1", target_branch="main")
    checked = edit_and_capture(ws)
    later = edit_and_capture(ws, "def add(a, b):\n    return a - b\n")  # changed after the check
    assert later.tree_hash != checked.tree_hash
    before = git(target, "rev-parse", "main")
    with pytest.raises(PromotionRefused, match="a change after the check has no verdict"):
        promote(ws, later, verdict(checked))
    assert git(target, "rev-parse", "main") == before


def test_isolation_promotion_binding_refuses_a_capture_that_names_another_tree(
    target: Path, runs: Path
):
    ws = create_run_workspace(target, runs, "r1", target_branch="main")
    cap = edit_and_capture(ws)
    forged = isolation.Capture(cap.commit, "0" * 40, cap.changed_files, (), False)
    with pytest.raises(PromotionRefused, match="a change after the check has no verdict"):
        promote(ws, forged, PromotionRequest("PASS", "0" * 40))
    # the verdict names the real tree but the capture's recorded tree is another one: the evidence is for that other
    # tree, so the commit is not promoted on it
    with pytest.raises(PromotionRefused, match="a change after the check has no verdict"):
        promote(ws, forged, PromotionRequest("PASS", cap.tree_hash))
    assert git(target, "rev-parse", "main") == ws.base_commit


@pytest.mark.parametrize("outcome", ["PASS", "PASS_BY_EXCEPTION"])
def test_isolation_promotion_binding_moves_a_branch_that_is_not_checked_out(
    target: Path, runs: Path, outcome: str, method: str
):
    ws = make_ws(target, runs, method)
    cap = edit_and_capture(ws)
    assert promote(ws, cap, verdict(cap, outcome)) == cap.commit
    assert git(target, "rev-parse", "main") == cap.commit
    assert git(target, "rev-parse", "main^{tree}") == cap.tree_hash
    assert git(target, "branch", "--show-current") == "dev"


def test_isolation_promotion_binding_moves_a_checked_out_branch_and_its_files(
    target: Path, runs: Path
):
    git(target, "checkout", "-q", "main")
    ws = create_run_workspace(target, runs, "r1")
    assert ws.target_branch == "main"
    cap = edit_and_capture(ws)
    promote(ws, cap, verdict(cap))
    assert git(target, "rev-parse", "main") == cap.commit
    assert "+ 0" in (target / "app.py").read_text(encoding="utf-8")


def test_isolation_promotion_binding_will_not_touch_uncommitted_work_in_the_target(
    target: Path, runs: Path
):
    git(target, "checkout", "-q", "main")
    ws = create_run_workspace(target, runs, "r1")
    cap = edit_and_capture(ws)
    (target / "notes.txt").write_text("mine", encoding="utf-8")
    git(target, "add", "notes.txt")
    with pytest.raises(PromotionRefused, match="uncommitted changes"):
        promote(ws, cap, verdict(cap))
    assert git(target, "rev-parse", "main") == ws.base_commit


def test_isolation_capture_lists_changes_and_ignored_files(target: Path, runs: Path):
    (target / ".gitignore").write_text("*.cache\n", encoding="utf-8")
    git(target, "add", "-A")
    git(target, *IDENT, "commit", "-q", "-m", "ignore")
    ws = create_run_workspace(target, runs, "r1", target_branch="dev")
    (ws.path / "new.py").write_text("x = 1\n", encoding="utf-8")
    (ws.path / "hidden.cache").write_text("a change git ignores\n", encoding="utf-8")
    cap = capture(ws)
    assert cap.changed_files == ("new.py",)
    assert "hidden.cache" in cap.ignored_paths


def test_isolation_capture_lists_both_halves_of_a_moved_file_and_an_unusual_name(
    target: Path, runs: Path
):
    """git diff --name-only alone reports only the new path of a rename, hiding the deletion from any analysis."""
    ws = create_run_workspace(target, runs, "r1", target_branch="dev")
    (ws.path / "app.py").rename(ws.path / "moved.py")
    (ws.path / "caf\u00e9 note.txt").write_text("x\n", encoding="utf-8")
    cap = capture(ws)
    assert set(cap.changed_files) == {"app.py", "moved.py", "caf\u00e9 note.txt"}


def test_isolation_capture_of_an_untouched_workspace_has_the_base_tree(target: Path, runs: Path):
    ws = create_run_workspace(target, runs, "r1", target_branch="main")
    cap = capture(ws)
    assert cap.changed_files == ()
    assert cap.tree_hash == git(target, "rev-parse", "main^{tree}")


def test_isolation_containment_report_says_what_is_not_contained():
    report = containment_report()
    text = " ".join(report["not_contained"])  # type: ignore[arg-type]
    assert "network" in text and "filesystem" in text and "environment" in text
    assert "push to the target repository" in text
    assert report["sandbox"] == "none"


def test_isolation_cleanup_lists_disk_use_and_removes_a_workspace_with_read_only_objects(
    target: Path, runs: Path
):
    ws = create_run_workspace(target, runs, "r1", target_branch="main")
    usage = workspace_disk_use(runs)
    assert usage["r1"] > 0
    remove_workspace(ws)
    assert not ws.path.exists()
    assert workspace_disk_use(runs) == {}


# ---- review findings: hooks, ignored files, history, linked worktrees ------------------------------------------


def test_isolation_capture_runs_no_hook_the_provider_planted(
    target: Path, runs: Path, tmp_path: Path
):
    ws = create_run_workspace(target, runs, "r1", target_branch="main")
    marker = tmp_path / "hook-ran"
    hook = ws.path / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\necho ran > '{marker.as_posix()}'\n", encoding="utf-8")
    hook.chmod(0o755)
    (ws.path / ".git" / "config").write_text(
        (ws.path / ".git" / "config").read_text(encoding="utf-8")
        + f"[core]\n\thooksPath = {(ws.path / '.git' / 'hooks').as_posix()}\n",
        encoding="utf-8",
    )
    edit_and_capture(ws)
    assert not marker.exists()


def test_isolation_capture_removes_ignored_files_so_checks_see_exactly_the_captured_tree(
    target: Path, runs: Path
):
    ws = create_run_workspace(target, runs, "r1", target_branch="dev")
    (ws.path / ".git" / "info" / "exclude").write_text("*.hidden\n", encoding="utf-8")
    (ws.path / "helper.hidden").write_text("x = 1\n", encoding="utf-8")
    cap = capture(ws)
    assert "helper.hidden" in cap.ignored_paths
    assert not (ws.path / "helper.hidden").exists()
    assert git(ws.path, "status", "--porcelain", "--ignored") == ""


def test_isolation_promotion_refuses_a_commit_that_does_not_descend_from_the_base(
    target: Path, runs: Path
):
    ws = create_run_workspace(target, runs, "r1", target_branch="main")
    git(ws.path, "checkout", "-q", "--orphan", "other")
    (ws.path / "app.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
    cap = capture(ws)
    with pytest.raises(PromotionRefused, match="descend"):
        promote(ws, cap, verdict(cap))
    assert git(target, "rev-parse", "main") == ws.base_commit


def test_isolation_promotion_will_not_touch_a_dirty_linked_worktree_holding_the_branch(
    target: Path, runs: Path, tmp_path: Path
):
    linked = tmp_path / "linked"
    git(target, "worktree", "add", "-q", str(linked), "main")
    ws = create_run_workspace(target, runs, "r1", target_branch="main")
    cap = edit_and_capture(ws)
    (linked / "notes.txt").write_text("mine", encoding="utf-8")
    git(linked, "add", "notes.txt")
    with pytest.raises(PromotionRefused, match="uncommitted changes"):
        promote(ws, cap, verdict(cap))
    assert git(target, "rev-parse", "main") == ws.base_commit


def test_isolation_promotion_updates_the_files_of_a_clean_linked_worktree(
    target: Path, runs: Path, tmp_path: Path
):
    linked = tmp_path / "linked"
    git(target, "worktree", "add", "-q", str(linked), "main")
    ws = create_run_workspace(target, runs, "r1", target_branch="main")
    cap = edit_and_capture(ws)
    promote(ws, cap, verdict(cap))
    assert git(target, "rev-parse", "main") == cap.commit
    assert "+ 0" in (linked / "app.py").read_text(encoding="utf-8")


# ---- second review: replace refs, repository-local config, inherited GIT_* -------------------------------------


def test_isolation_a_replace_ref_in_the_clone_cannot_hide_history_loss_from_promotion(
    target: Path, runs: Path
):
    ws = create_run_workspace(target, runs, "r1", target_branch="main")
    git(ws.path, "checkout", "-q", "--orphan", "evil")
    (ws.path / "app.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
    git(ws.path, *IDENT, "commit", "-qam", "orphan")
    orphan = git(ws.path, "rev-parse", "HEAD")
    forged = git(
        ws.path, *IDENT, "commit-tree", f"{orphan}^{{tree}}", "-p", ws.base_commit, "-m", "fake"
    )
    git(ws.path, "replace", orphan, forged)
    cap = capture(ws)
    with pytest.raises(PromotionRefused, match="descend"):
        promote(ws, cap, verdict(cap))
    assert git(target, "rev-parse", "main") == ws.base_commit


def test_isolation_a_replace_ref_cannot_hide_a_changed_file_from_the_capture(
    target: Path, runs: Path
):
    ws = create_run_workspace(target, runs, "r1", target_branch="main")
    (ws.path / "evil.py").write_text("x = 1\n", encoding="utf-8")
    git(ws.path, "add", "-A")
    tree = git(ws.path, "write-tree")
    fake = git(ws.path, *IDENT, "commit-tree", tree, "-p", ws.base_commit, "-m", "x")
    git(ws.path, "replace", ws.base_commit, fake)
    cap = capture(ws)
    assert "evil.py" in cap.changed_files


def test_isolation_config_the_provider_added_to_the_clone_does_not_run_during_capture(
    target: Path, runs: Path, tmp_path: Path
):
    ws = create_run_workspace(target, runs, "r1", target_branch="main")
    marker = tmp_path / "filter-ran"
    script = tmp_path / "filter.py"
    script.write_text(
        f"import sys\nopen({str(marker)!r}, 'w').write('x')\nsys.stdout.write(sys.stdin.read())\n",
        encoding="utf-8",
    )
    config = ws.path / ".git" / "config"
    config.write_text(
        config.read_text(encoding="utf-8")
        + f'[filter "x"]\n\tclean = "{sys.executable.replace(chr(92), "/")}" "{script.as_posix()}"\n'
        + "[commit]\n\tgpgsign = true\n",
        encoding="utf-8",
    )
    (ws.path / ".gitattributes").write_text("*.txt filter=x\n", encoding="utf-8")
    (ws.path / "note.txt").write_text("hi\n", encoding="utf-8")
    cap = capture(ws)
    assert not marker.exists()
    assert "note.txt" in cap.changed_files
    assert "filter" not in config.read_text(encoding="utf-8")


def test_isolation_git_variables_in_the_environment_cannot_point_capture_at_the_target(
    target: Path, runs: Path, monkeypatch
):
    ws = create_run_workspace(target, runs, "r1", target_branch="dev")
    before = git(target, "rev-parse", "dev")
    monkeypatch.setenv("GIT_DIR", str(target / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(target))
    (ws.path / "app.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
    capture(ws)
    assert git(target, "rev-parse", "dev") == before


# ---- the optional copy-on-write fast path (work order 7a4669cb, task 2c4a08fb) ---------------------------------------


def _object_files(root: Path) -> list[Path]:
    return [p for p in (root / ".git" / "objects").rglob("*") if p.is_file()]


def test_isolation_fast_path_is_off_unless_asked_for(target: Path, runs: Path, monkeypatch):
    def boom(src, dst):
        raise AssertionError("the reflink path ran without being asked for")

    monkeypatch.setattr(isolation, "reflink_tree", boom)
    ws = create_run_workspace(target, runs, "r1", target_branch="main")
    assert ws.clone_method == "clone"


def test_isolation_fast_path_workspace_holds_the_same_repository_as_the_clone(
    target: Path, runs: Path, monkeypatch
):
    slow = create_run_workspace(target, runs, "slow", target_branch="main")
    monkeypatch.setattr(isolation, "reflink_tree", _copy_objects)
    fast = create_run_workspace(target, runs, "fast", target_branch="main", fast_clone=True)
    assert fast.clone_method == "reflink" and slow.clone_method == "clone"
    assert (fast.path / "app.py").read_bytes() == (slow.path / "app.py").read_bytes()
    assert git(fast.path, "rev-parse", "HEAD") == fast.base_commit == slow.base_commit
    assert git(fast.path, "branch", "--show-current") == fast.run_branch
    assert git(fast.path, "remote") == "" and git(fast.path, "status", "--porcelain") == ""
    assert capture(fast).tree_hash == capture(slow).tree_hash


def test_isolation_fast_path_files_are_the_clones_own_and_a_write_does_not_reach_the_target(
    target: Path, runs: Path, monkeypatch
):
    monkeypatch.setattr(isolation, "reflink_tree", _copy_objects)
    ws = create_run_workspace(target, runs, "r1", target_branch="main", fast_clone=True)
    target_objects = {p.relative_to(target): p for p in _object_files(target)}
    for mine in _object_files(ws.path):
        original = target_objects[mine.relative_to(ws.path)]
        assert not mine.samefile(original) and mine.stat().st_nlink == 1
    victim = next(iter(target_objects.values()))
    before = victim.read_bytes()
    mine = ws.path / victim.relative_to(target)
    os.chmod(mine, 0o600)
    mine.write_bytes(b"provider wrote here")
    assert victim.read_bytes() == before


def test_isolation_fast_path_refuses_a_copy_that_is_a_hardlink_and_clones_instead(
    target: Path, runs: Path, monkeypatch
):
    """A file system answering a reflink with a hardlink would give the provider a write path into the target."""

    def hardlink(src: Path, dst: Path) -> None:
        for root, _dirs, files in os.walk(src):
            target_dir = dst / Path(root).relative_to(src)
            target_dir.mkdir(exist_ok=True)
            for name in files:
                os.link(Path(root, name), target_dir / name)

    monkeypatch.setattr(isolation, "reflink_tree", hardlink)
    ws = create_run_workspace(target, runs, "r1", target_branch="main", fast_clone=True)
    assert ws.clone_method == "clone"
    originals = {p.relative_to(target): p for p in _object_files(target)}
    for mine in _object_files(ws.path):
        assert not mine.samefile(originals[mine.relative_to(ws.path)])


def test_isolation_fast_path_falls_back_when_the_file_system_cannot_reflink(
    target: Path, runs: Path, monkeypatch
):
    def unsupported(src, dst):
        (dst / "pack").mkdir(exist_ok=True)
        (dst / "pack" / "half-copied").write_bytes(b"x")
        raise isolation.CowUnavailable("this file system cannot reflink")

    monkeypatch.setattr(isolation, "reflink_tree", unsupported)
    ws = create_run_workspace(target, runs, "r1", target_branch="main", fast_clone=True)
    assert ws.clone_method == "clone"
    assert not list(ws.path.rglob("half-copied"))
    assert git(ws.path, "rev-parse", "HEAD") == ws.base_commit


@pytest.mark.parametrize("name", ["info/alternates", "http-alternates"])
def test_isolation_fast_path_is_not_taken_for_a_target_whose_objects_live_elsewhere(
    target: Path, runs: Path, monkeypatch, name: str
):
    def boom(src, dst):
        raise AssertionError("a store with alternates must not be reflinked")

    store = target / ".git" / "objects" / name
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(str(target / ".git" / "objects") + "\n", encoding="utf-8")
    monkeypatch.setattr(isolation, "reflink_tree", boom)
    ws = create_run_workspace(target, runs, "r1", target_branch="main", fast_clone=True)
    assert ws.clone_method == "clone"


def test_isolation_cow_refuses_a_link_in_the_object_store(tmp_path: Path):
    from core.verified_runs.cow import CowUnavailable, reflink_tree

    src, dst = tmp_path / "objects", tmp_path / "copy"
    src.mkdir()
    dst.mkdir()
    (src / "a").write_bytes(b"x")
    try:
        os.symlink(tmp_path / "elsewhere", src / "link")
    except OSError:
        pytest.skip("this account cannot create symlinks")
    with pytest.raises(CowUnavailable, match="link"):
        reflink_tree(src, dst)


def test_isolation_cow_refuses_a_link_whatever_the_platform_can_create(tmp_path: Path, monkeypatch):
    from core.verified_runs import cow

    src = tmp_path / "objects"
    src.mkdir()
    (src / "a").write_bytes(b"x")
    (src / "ln").write_bytes(b"y")
    real = os.lstat

    def lstat(path, *args, **kwargs):
        found = real(path, *args, **kwargs)
        if Path(path).name != "ln":
            return found
        return os.stat_result((stat.S_IFLNK | 0o777, *found[1:]))

    monkeypatch.setattr(cow.os, "lstat", lstat)
    with pytest.raises(cow.CowUnavailable, match="link"):
        cow._plain_entries(src)  # what reflink_tree runs first on a platform that can reflink


@pytest.mark.parametrize("platform", ["win32", "freebsd14"])
def test_isolation_cow_is_unavailable_where_it_is_not_implemented(
    tmp_path: Path, monkeypatch, platform: str
):
    from core.verified_runs import cow

    monkeypatch.setattr(cow.sys, "platform", platform)
    with pytest.raises(cow.CowUnavailable):
        cow.reflink_tree(tmp_path, tmp_path)


def test_isolation_cow_on_a_file_system_that_can_reflink(tmp_path: Path):
    """Runs only where DS_REFLINK_TEST_DIR names a folder on btrfs, XFS (reflink=1) or APFS; elsewhere it is skipped."""
    base = os.environ.get("DS_REFLINK_TEST_DIR")
    if not base:
        pytest.skip("DS_REFLINK_TEST_DIR is not set: no reflink-capable file system to test on")
    root = Path(base) / f"cow-{os.getpid()}"
    try:
        repo = root / "target"
        repo.mkdir(parents=True)
        git(repo, "init", "-q", "-b", "main")
        (repo / "app.py").write_text("x = 1\n" * 2000, encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, *IDENT, "commit", "-q", "-m", "base")
        git(repo, "gc", "-q")
        ws = create_run_workspace(repo, root / "runs", "r1", target_branch="main", fast_clone=True)
        assert ws.clone_method == "reflink", "the file system did not reflink"
        theirs = {p.relative_to(repo): p for p in _object_files(repo)}
        assert theirs
        for mine in _object_files(ws.path):
            assert not mine.samefile(theirs[mine.relative_to(ws.path)])
        victim = max(theirs.values(), key=lambda p: p.stat().st_size)
        before = victim.read_bytes()
        mine = ws.path / victim.relative_to(repo)
        os.chmod(mine, 0o600)
        mine.write_bytes(b"provider wrote here")
        assert victim.read_bytes() == before
        git(ws.path, "branch", "-f", "main", ws.base_commit)
        assert git(repo, "rev-parse", "main") == ws.base_commit
    finally:
        shutil.rmtree(root, ignore_errors=True)
