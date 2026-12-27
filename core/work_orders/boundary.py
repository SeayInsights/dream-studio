"""Work-order module boundary: parse the declared clause, and test a path against it.

A work order declares what it owns in its description as ``Module boundary: a, b, c.``.
This module is the single definition of how that clause is produced and read. The
producer (``mutations.compose_module_boundary``, ``amend_boundary``) and the consumers
(admission, delivery-boundary, project queries) all import it, so a producer cannot emit
what a consumer discards.
"""

from __future__ import annotations

import re
from pathlib import Path

#: A plain directory or file name with no separator -- ``docs``, ``schemas``, ``tests``.
#: Kept narrow so a fragment of prose swept into the clause cannot pass as a path.
_BARE_PATH_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


def is_boundary_path(part: str) -> bool:
    """Whether a comma-separated boundary entry names a path rather than prose."""
    if not part:
        return False
    return "/" in part or "." in part or bool(_BARE_PATH_NAME.match(part))


def boundary_globs(description: str) -> list[str]:
    """Parse a description's ``Module boundary: a, b, c.`` clause into path prefixes.

    Returns [] when no boundary is declared.

    A bare top-level directory counts: requiring ``/`` or ``.`` dropped ``docs``,
    ``schemas``, ``config``, ``tests`` and ``dist``, so a work order owned less than it
    declared. The clause stops at a newline, so it cannot run on into the next paragraph.
    """
    match = re.search(r"Module boundary:\s*([^.\n]+(?:\.[a-z]+[^.\n]*)*)", description or "")
    if not match:
        return []
    parts = [p.strip().rstrip(".").strip() for p in match.group(1).split(",")]
    return [p for p in parts if is_boundary_path(p)]


def _resolve(path_str: str) -> Path | None:
    try:
        return Path(path_str).expanduser().resolve()
    except (OSError, ValueError):
        return None


def path_in_boundary(file_path: str, project_path: str, globs: list[str]) -> bool:
    """True when ``file_path`` falls under any declared prefix, or no boundary is declared.

    Prefix semantics: ``core/x.py`` matches exactly, ``docs`` matches the subtree. A declared
    file claims that file, not its neighbours. A path that cannot be resolved, or that lies
    outside the project, returns True -- the caller must not treat True as "inside".
    """
    if not globs:
        return True
    resolved = _resolve(file_path)
    root = _resolve(project_path)
    if resolved is None or root is None:
        return True
    try:
        rel = resolved.relative_to(root).as_posix()
    except ValueError:
        # Windows paths compare case-insensitively.
        try:
            rel = Path(str(resolved).lower()).relative_to(Path(str(root).lower())).as_posix()
        except ValueError:
            return True
    rel_lower = rel.lower()
    for g in globs:
        g_norm = g.replace("\\", "/").strip("/").lower()
        if rel_lower == g_norm or rel_lower.startswith(g_norm.rstrip("/") + "/"):
            return True
    return False
