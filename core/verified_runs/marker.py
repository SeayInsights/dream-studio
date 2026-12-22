"""The marker a Studio-managed run workspace carries, and how a consumer reads it (work order e35ea1de).

A workspace Studio creates sits in ``<runs>/<run_id>`` on the branch ``studio/run/<run_id>``. Beside it, outside the
clone (a provider's mediated tools cannot reach it), is ``.studio-<run_id>.marker.json``. A consumer asks
``ds verified-run marker <path>`` and gets one of three answers:

* ``managed``      the marker is present and consistent with the directory and its branch;
* ``not_managed``  there is no marker and nothing claims the directory is a Studio run;
* ``unreadable``   something claims it is a Studio run (the branch name, a marker file) but the marker cannot be
                   trusted: missing, unparsable, the wrong schema, missing fields, another run's, or a branch that
                   disagrees. It is never reported as ``not_managed``, so a damaged marker cannot make a managed run
                   look like ordinary work.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from core.verified_runs.isolation import RunWorkspace

MARKER_SCHEMA = "dream_studio.verified_run_marker.v1"
MANAGED_BRANCH_PREFIX = "studio/run/"
_MARKER_KEYS = ("schema", "run_id", "target_repo", "target_branch", "base_commit", "run_branch")


def marker_file(workspace_path: Path) -> Path:
    path = Path(workspace_path)
    return path.parent / f".studio-{path.name}.marker.json"


def write_marker(workspace: "RunWorkspace") -> Path:
    body = {
        "schema": MARKER_SCHEMA,
        "run_id": workspace.run_id,
        "target_repo": str(workspace.target_repo),
        "target_branch": workspace.target_branch,
        "base_commit": workspace.base_commit,
        "run_branch": workspace.run_branch,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    target = marker_file(workspace.path)
    target.write_text(json.dumps(body, indent=2, sort_keys=True), encoding="utf-8")
    return target


@dataclass(frozen=True)
class MarkerReading:
    status: str  # managed | not_managed | unreadable
    detail: str = ""
    marker: dict[str, Any] | None = None


def _branch_of(path: Path) -> str | None:
    """The branch HEAD names, read from the file, so no git process and no inherited GIT_* variable is involved."""
    dot_git = path / ".git"
    if dot_git.is_file():
        # A linked worktree: ``.git`` is a file that says where its own git folder, and so its HEAD, is.
        pointer = dot_git.read_text(encoding="utf-8").strip()
        if not pointer.startswith("gitdir:"):
            return None
        git_dir = Path(pointer.removeprefix("gitdir:").strip())
        head = (git_dir if git_dir.is_absolute() else path / git_dir) / "HEAD"
    else:
        head = dot_git / "HEAD"
    if not head.is_file():
        return None
    text = head.read_text(encoding="utf-8").strip()
    prefix = "ref: refs/heads/"
    return text.removeprefix(prefix) if text.startswith(prefix) else None


def _checkout_root(path: Path) -> Path:
    """The folder that holds the ``.git`` this path is inside, or the path itself when there is none."""
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return candidate
    return path


def read_marker(workspace_path: Path) -> MarkerReading:
    """The answer for the checkout ``workspace_path`` is in: a relative path, ``.``, or a sub-folder of a run is read
    as the run it belongs to."""
    path = Path(workspace_path)
    if not path.is_dir():
        raise NotADirectoryError(f"{path} is not a directory")
    path = _checkout_root(path.resolve())
    try:
        branch = _branch_of(path)
    except (OSError, ValueError) as exc:
        return MarkerReading("unreadable", f"the checkout's HEAD cannot be read: {exc}")
    on_managed_branch = bool(branch and branch.startswith(MANAGED_BRANCH_PREFIX))
    file = marker_file(path)
    if not file.exists():
        if on_managed_branch:
            return MarkerReading(
                "unreadable",
                f"the branch {branch!r} is a Studio run branch but {file.name} is missing",
            )
        return MarkerReading("not_managed", "no marker and not on a Studio run branch")
    try:
        body = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return MarkerReading("unreadable", f"{file.name} cannot be parsed: {exc}")
    if not isinstance(body, dict) or body.get("schema") != MARKER_SCHEMA:
        return MarkerReading("unreadable", f"{file.name} is not a {MARKER_SCHEMA} marker")
    missing = [k for k in _MARKER_KEYS if not isinstance(body.get(k), str) or not body.get(k)]
    if missing:
        return MarkerReading("unreadable", f"{file.name} lacks: {', '.join(missing)}")
    if body["run_id"] != path.name:
        return MarkerReading(
            "unreadable", f"{file.name} is for run {body['run_id']!r}, not {path.name!r}"
        )
    if on_managed_branch and branch != body["run_branch"]:
        return MarkerReading(
            "unreadable",
            f"the checked-out branch {branch!r} is not the marker's {body['run_branch']!r}",
        )
    return MarkerReading("managed", "marker read", body)
