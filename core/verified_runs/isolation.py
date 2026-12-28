"""The workspace a Studio-managed run executes in, and the only code that moves the target branch.

WHY A CLONE AND NOT A WORKTREE. A git worktree shares the repository's refs and object store with the checkout it
came from, so a provider working inside one can move the target branch (``git branch -f main <sha>``) without any
approval from Dream Studio. ``tests/unit/test_verified_run_isolation.py`` runs exactly that against a worktree to show
it, and against this module's workspace to show it does not happen. A run therefore gets its own repository: a clone
made with ``--no-hardlinks`` and with the remote removed, so no push path back to the target is configured.

FAST PATH, OPTIONAL. ``create_run_workspace(fast_clone=True)`` builds the same repository without copying the object
store byte by byte: where the file system can reflink, ``cow.reflink_tree`` makes each object file a copy-on-write copy
(its own inode, blocks shared until written), then the run branch is checked out from it. Every property above holds
and each is checked on this path: no file in the copy is the target's file or a hardlink (``cow.assert_unshared``), the
copy has no remote, and a target whose objects reach another store (alternates, a shallow or partial clone) is not
reflinked at all. Anything that goes wrong removes the half-built folder and the ordinary clone runs; the workspace's
``clone_method`` says which one made it.

WHAT THIS DOES NOT CONTAIN, and says so. A provider process that can run a shell can still name the target
repository's path and push to it, read or write files outside the workspace and reach the network. This module does not
sandbox the process. Two controls cover that and neither is this module's alone: mediation (the provider adapter
denies shell and network tools by default) and the detective check in ``promote``, which refuses when the target
branch has moved since the run's recorded base. ``containment_report`` lists what stays uncontained so a verdict can
carry it.

PROMOTION is the only function here that writes the target ref. It refuses unless the verdict it is given names the
exact tree that is about to be promoted and allows promotion, so a tree changed after the check cannot ride on an old
verdict.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from core.verified_runs.cow import CowUnavailable, assert_unshared, reflink_tree
from core.verified_runs.marker import marker_file, write_marker

_STUDIO_IDENT = ("-c", "user.name=dream-studio", "-c", "user.email=studio@localhost")


def _hardened(ws: Path) -> tuple[str, ...]:
    """git options for steps Studio runs inside a clone the provider could write to.

    No repository hook runs and no file-system monitor is started, whatever the clone's own .git holds. (The policy
    also refuses a mediated write under .git; this covers a clone someone else altered.)
    """
    empty = Path(ws).resolve().parent / ".studio-empty-hooks"
    empty.mkdir(parents=True, exist_ok=True)
    return (
        "-c",
        f"core.hooksPath={empty.as_posix()}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "commit.gpgsign=false",
    )


_ALLOWING_OUTCOMES = frozenset({"PASS", "PASS_BY_EXCEPTION"})
_MAX_IGNORED_LISTED = 200


class IsolationError(Exception):
    """A workspace could not be created, captured or promoted, with the reason."""


class PromotionRefused(IsolationError):
    """Promotion did not happen; the message names the reason and the target is unchanged."""


@dataclass(frozen=True)
class RunWorkspace:
    run_id: str
    path: Path
    target_repo: Path
    target_branch: str
    base_commit: str
    run_branch: str
    #: "clone" (``git clone --no-hardlinks``) or "reflink" (the copy-on-write fast path)
    clone_method: str = "clone"


@dataclass(frozen=True)
class Capture:
    """What the run left behind, as Dream Studio saw it after the provider stopped."""

    commit: str
    tree_hash: str
    changed_files: tuple[str, ...]
    ignored_paths: tuple[str, ...]
    ignored_truncated: bool


@dataclass(frozen=True)
class PromotionRequest:
    """The part of a verdict promotion needs. The verdict engine supplies these two facts and nothing else."""

    outcome: str
    tree_hash: str


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env(),
    )
    if check and result.returncode != 0:
        raise IsolationError(
            f"git {' '.join(args)} failed in {cwd}: {result.stderr.strip() or result.stdout.strip()}"
        )
    return result


# The only GIT_* variables a Studio git call inherits: which config files to read. Any other (GIT_DIR, GIT_WORK_TREE,
# GIT_INDEX_FILE, an object directory) would point the call at a repository Studio did not choose.
_GIT_ENV_KEPT = frozenset(
    {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM", "GIT_EXEC_PATH"}
)


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in _GIT_ENV_KEPT}
    env["GIT_TERMINAL_PROMPT"] = "0"
    # A replace ref the provider wrote in the clone would change what the ancestry and diff questions answer.
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def create_run_workspace(
    target_repo: Path,
    runs_root: Path,
    run_id: str,
    target_branch: str | None = None,
    base_ref: str | None = None,
    fast_clone: bool = False,
) -> RunWorkspace:
    """Clone ``target_repo`` into ``runs_root/run_id`` at the tip of ``target_branch``.

    ``target_branch`` defaults to the branch the target checkout has checked out. ``base_ref`` starts the run
    somewhere other than the branch tip. The workspace lives outside the target checkout and the clone's remote is
    removed, so nothing in it can push back. ``fast_clone`` asks for the copy-on-write path (see the module note); it
    changes how long the workspace takes to build, not what it is.
    """
    target_repo = Path(target_repo).resolve()
    runs_root = Path(runs_root).resolve()
    if not target_repo.is_dir():
        raise IsolationError(f"{target_repo} is not a folder")
    inside = _git(target_repo, "rev-parse", "--is-inside-work-tree", check=False)
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        raise IsolationError(f"{target_repo} is not a git working tree")
    if runs_root == target_repo or target_repo in runs_root.parents:
        raise IsolationError("the runs folder must be outside the target checkout")
    branch = (
        target_branch
        or _git(target_repo, "symbolic-ref", "--short", "HEAD", check=False).stdout.strip()
    )
    if not branch:
        raise IsolationError(
            "the target checkout is on a detached HEAD; name a branch to promote to first"
        )
    # Promotion writes refs/heads/<branch> and nothing else. A tag, ``origin/main`` or ``HEAD`` resolves to a commit and
    # would start a paid run, then be refused at the end for not being a local branch.
    # ``show-ref --verify`` takes the ref's exact name; ``rev-parse`` would read ``refs/heads/main~0`` as a revision.
    if _git(
        target_repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False
    ).returncode:
        raise IsolationError(
            f"{branch!r} is not a local branch of {target_repo}; name the branch a passing run should move"
        )
    base = _git(
        target_repo, "rev-parse", "--verify", f"{base_ref or branch}^{{commit}}"
    ).stdout.strip()
    path = runs_root / run_id
    if path.exists():
        raise IsolationError(f"workspace already exists: {path}")
    runs_root.mkdir(parents=True, exist_ok=True)
    run_branch = f"studio/run/{run_id}"
    method = (
        "reflink"
        if fast_clone and _reflink_clone(target_repo, runs_root, path, base, run_branch)
        else "clone"
    )
    if method == "clone":
        _git(runs_root, "clone", "--no-hardlinks", "--no-checkout", str(target_repo), str(path))
        _git(path, "checkout", "-q", "-b", run_branch, base)
        _git(path, "remote", "remove", "origin")
    # The clone's configuration as Studio left it. A provider that got a line into .git/config (a filter or signing
    # program git would run) is undone before every capture and after every check.
    shutil.copyfile(path / ".git" / "config", _pristine_config(path))
    workspace = RunWorkspace(run_id, path, target_repo, branch, base, run_branch, method)
    write_marker(workspace)
    return workspace


def _remove_tree(path: Path) -> None:
    def _writable(func, name, _exc):  # git object files are read-only on Windows
        os.chmod(name, stat.S_IWRITE)
        func(name)

    shutil.rmtree(path, onexc=_writable)


def _reflink_clone(
    target_repo: Path, runs_root: Path, path: Path, base: str, run_branch: str
) -> bool:
    """Build the run's repository from a copy-on-write copy of the target's object store; False means "not done".

    On False nothing is left at ``path`` and the caller runs the ordinary clone. A target whose objects live partly
    elsewhere is refused, because a copy of ``objects/`` alone would not be the whole store (and an alternate is a
    path into the target's files).
    """
    try:
        objects = Path(
            _git(
                target_repo, "rev-parse", "--path-format=absolute", "--git-path", "objects"
            ).stdout.strip()
        )
        common = Path(
            _git(
                target_repo, "rev-parse", "--path-format=absolute", "--git-common-dir"
            ).stdout.strip()
        )
        for name in ("info/alternates", "http-alternates"):
            if (objects / name).exists():
                raise CowUnavailable(f"the target's object store has {name}")
        if (common / "shallow").exists() or (common / "info" / "grafts").exists():
            raise CowUnavailable("the target is a shallow or grafted repository")
        _git(runs_root, "init", "-q", str(path))
        reflink_tree(objects, path / ".git" / "objects")
        assert_unshared(objects, path / ".git" / "objects")
        _git(path, "cat-file", "-e", f"{base}^{{commit}}")
        _git(path, "checkout", "-q", "-b", run_branch, base)
        if _git(path, "remote", check=False).stdout.strip():
            raise CowUnavailable("the copy has a remote")
        return True
    except (CowUnavailable, IsolationError, OSError):
        if path.exists():
            _remove_tree(path)
        return False


def _pristine_config(ws: Path) -> Path:
    return Path(ws).resolve().parent / f".studio-{Path(ws).name}.gitconfig"


def _reset_config(ws: Path) -> None:
    saved = _pristine_config(ws)
    if saved.exists():
        shutil.copyfile(saved, Path(ws) / ".git" / "config")


def capture(workspace: RunWorkspace) -> Capture:
    """Commit what the provider left in the workspace and return the tree hash and commit.

    Done by Dream Studio after the provider has stopped, so the tree the evidence is bound to is the tree on disk, not
    the provider's account of it. Files the provider wrote that git ignores are listed, because a change hidden from
    the tree is still a change the tests may have run against.
    """
    ws = workspace.path
    _reset_config(ws)
    safe = _hardened(ws)
    _git(ws, *safe, "add", "-A")
    _git(
        ws,
        *safe,
        *_STUDIO_IDENT,
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        f"studio run {workspace.run_id}",
    )
    commit = _git(ws, "rev-parse", "HEAD").stdout.strip()
    tree = _git(ws, "rev-parse", "HEAD^{tree}").stdout.strip()
    # --no-renames: a moved file is its old path deleted and its new path added, and both are changes. Without it git
    # reports only the new path, and the deleted half never reaches an analysis. -z keeps unusual names unquoted.
    changed = [
        name
        for name in _git(
            ws, "diff", "--name-only", "--no-renames", "-z", workspace.base_commit, commit
        ).stdout.split("\0")
        if name
    ]
    ignored = _git(
        ws, *safe, "ls-files", "--others", "--ignored", "--exclude-standard"
    ).stdout.splitlines()
    # What a check runs against must be exactly the captured tree. A file git ignores is listed above and then removed,
    # so no check can pass on a file the tree does not contain.
    restore(workspace, commit)
    return Capture(
        commit=commit,
        tree_hash=tree,
        changed_files=tuple(changed),
        ignored_paths=tuple(ignored[:_MAX_IGNORED_LISTED]),
        ignored_truncated=len(ignored) > _MAX_IGNORED_LISTED,
    )


def restore(workspace: RunWorkspace, commit: str) -> None:
    """Make the working directory exactly ``commit``: tracked files reset, untracked and ignored files removed."""
    ws = workspace.path
    _reset_config(ws)
    safe = _hardened(ws)
    _git(ws, *safe, "reset", "-q", "--hard", commit)
    _git(ws, *safe, "clean", "-ffdxq")


def _occupied(root: Path, rel: str) -> bool:
    """True when adding ``rel`` under ``root`` would overwrite something there: the path itself, a file where a
    folder would have to go, or a link (even one to a folder, even a dangling one) where a real folder would go.
    """
    if (root / rel).exists() or _is_link(root / rel):
        return True
    return any(
        _is_link(root / parent) or ((root / parent).exists() and not (root / parent).is_dir())
        for parent in Path(rel).parents
        if str(parent) != "."
    )


def _is_link(path: Path) -> bool:
    """A symbolic link or, on Windows, a junction: either one stands in for a folder that is not there."""
    return path.is_symlink() or os.path.isjunction(path)


def _restore_holder(holder: Path, tip: str) -> str:
    """Put a checkout back to ``tip`` after a merge failed partway; the sentence to append to the refusal.

    The checkout was clean before the merge (promote checked, and refused one with an assume-unchanged file, whose edits
    git does not report), so what a failed merge left is the merge's own partial work. Empty when the checkout is clean again; otherwise it says the checkout is not, because a refusal that left
    the owner's files changed and said nothing would be worse than the failure.
    """
    now = _git(holder, "rev-parse", "--verify", "HEAD", check=False).stdout.strip()
    if now != tip:
        # Something else moved the branch while this merge ran (another promotion that finished first). Resetting to
        # ``tip`` would delete that work, and what is checked out is no longer this merge's to put back.
        return (
            f"; the target branch is now at {now[:12] or 'an unreadable commit'}, not the {tip[:12]} promotion started "
            f"from, so the checkout at {holder} was left as it is"
        )
    _git(holder, "reset", "-q", "--hard", tip, check=False)
    left = _git(holder, "status", "--porcelain", check=False).stdout.strip()
    if not left:
        return ""
    return (
        f"; the checkout at {holder} was left with changes that are not yours "
        f"({', '.join(line.strip() for line in left.splitlines()[:5])}); run `git reset --hard {tip[:12]}` there "
        "once the cause is fixed"
    )


def _worktree_holding(repo: Path, ref: str) -> Path | None:
    """The working directory (the main checkout or a linked worktree) that has ``ref`` checked out, if any."""
    listing = _git(repo, "worktree", "list", "--porcelain").stdout
    path: Path | None = None
    for line in listing.splitlines():
        if line.startswith("worktree "):
            path = Path(line.removeprefix("worktree "))
        elif line.strip() == f"branch {ref}" and path is not None:
            return path
    return None


def promote(workspace: RunWorkspace, cap: Capture, request: PromotionRequest) -> str:
    """Move the target branch to the run's commit, only if the verdict allows this exact tree. Returns the commit.

    Every way this cannot go ahead is a ``PromotionRefused``, including a target git cannot answer about (the branch is
    gone, the folder is gone), so a caller handles one exception, not a traceback from whichever git call failed.
    """
    try:
        return _promote(workspace, cap, request)
    except PromotionRefused:
        raise
    except (IsolationError, OSError) as exc:
        raise PromotionRefused(f"promotion could not be checked or carried out: {exc}") from exc


def _promote(workspace: RunWorkspace, cap: Capture, request: PromotionRequest) -> str:
    """The checks and the write of ``promote``.

    The only function that writes the target ref. A refusal never moves the ref. One that comes after the checkout was
    touched (a filter failed partway) restores the checkout, and says so in the refusal if it could not.
    """
    if request.outcome not in _ALLOWING_OUTCOMES:
        raise PromotionRefused(f"verdict {request.outcome!r} does not allow promotion")
    actual_tree = _git(workspace.path, "rev-parse", f"{cap.commit}^{{tree}}").stdout.strip()
    if actual_tree != request.tree_hash or cap.tree_hash != request.tree_hash:
        raise PromotionRefused(
            f"the verdict is for tree {request.tree_hash}, the workspace holds {actual_tree}: a change after the check "
            "has no verdict"
        )
    base_tree = _git(
        workspace.path, "rev-parse", f"{workspace.base_commit}^{{tree}}"
    ).stdout.strip()
    if actual_tree == base_tree:
        raise PromotionRefused(
            "the run's tree is the base commit's: it changed nothing, and promoting it would write an empty commit"
        )
    target = workspace.target_repo
    ref = f"refs/heads/{workspace.target_branch}"
    tip = _git(target, "rev-parse", "--verify", ref).stdout.strip()
    if tip != workspace.base_commit:
        raise PromotionRefused(
            f"the target branch moved during the run (base {workspace.base_commit[:12]}, now {tip[:12]}); "
            "promotion by anything other than Dream Studio, or a newer change, is not silently overwritten"
        )
    ancestor = _git(
        workspace.path,
        "merge-base",
        "--is-ancestor",
        workspace.base_commit,
        cap.commit,
        check=False,
    )
    if ancestor.returncode != 0:
        raise PromotionRefused(
            "the run's commit does not descend from the base it started at, so promoting it would drop history"
        )
    _git(target, "fetch", "-q", str(workspace.path), cap.commit)
    holder = _worktree_holding(target, ref)
    if holder is not None:
        if _git(holder, "status", "--porcelain").stdout.strip():
            raise PromotionRefused(
                "the checkout that has the target branch has uncommitted changes; promotion will not touch them"
            )
        # `status` does not list an edit to a file marked assume-unchanged, and the cleanup after a failed merge
        # (`reset --hard`) would overwrite it. Git cannot say whether such a file holds work, so promotion does not go on.
        hidden = [
            entry[2:]
            for entry in _git(holder, "ls-files", "-v", "-z").stdout.split("\0")
            if entry[:1].islower()
        ]
        if hidden:
            raise PromotionRefused(
                "the checkout that has the target branch has files marked assume-unchanged, which git does not "
                "report when they are edited, so promotion cannot tell whether it would overwrite work: "
                f"{', '.join(hidden[:5])}"
            )
        # `status` does not list a file git ignores or excludes locally. A path the run adds would overwrite it.
        # -z: no quoting of unusual names. --no-renames: a rename onto a path is an add of that path.
        added = _git(
            holder, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=A", tip, cap.commit
        ).stdout.split("\0")
        shadowed = [rel for rel in added if rel and _occupied(holder, rel)]
        if shadowed:
            raise PromotionRefused(
                "the checkout that has the target branch holds files git does not list that the run adds, so "
                f"promotion would overwrite them: {', '.join(shadowed[:5])}"
            )
        try:
            _git(holder, "merge", "--ff-only", cap.commit)
        except IsolationError as exc:
            raise PromotionRefused(
                f"the checkout could not take the result (for example a filter such as LFS could not run): {exc}"
                f"{_restore_holder(holder, tip)}"
            ) from exc
    else:
        _git(target, "update-ref", ref, cap.commit, tip)
    return cap.commit


def containment_report() -> dict[str, object]:
    """What this isolation does and does not contain, for the capabilities output and every verdict."""
    return {
        "contained": [
            "the target repository's refs and objects: the run has its own repository and no configured remote",
            "the target branch: only promote() writes it, and only for a verdict naming the exact tree",
        ],
        "not_contained": [
            "filesystem reads and writes by the provider process outside the workspace",
            "network access by the provider process (it needs its own API)",
            "environment variables the provider process inherits unless the adapter builds the environment",
            "a push to the target repository by a provider that can run a shell and knows its path "
            "(detected afterwards by promote(), not prevented)",
        ],
        "sandbox": "none",
    }


def workspace_disk_use(runs_root: Path) -> dict[str, int]:
    """Bytes used by each run workspace under ``runs_root``."""
    usage: dict[str, int] = {}
    root = Path(runs_root)
    if not root.is_dir():
        return usage
    for child in sorted(p for p in root.iterdir() if p.is_dir()):
        usage[child.name] = sum(f.stat().st_size for f in child.rglob("*") if f.is_file())
    return usage


def remove_workspace(workspace: RunWorkspace) -> None:
    """Delete a run's workspace. Git object files are read-only on Windows, so clear that first."""
    _remove_tree(workspace.path)
    _pristine_config(workspace.path).unlink(missing_ok=True)
    marker_file(workspace.path).unlink(missing_ok=True)
