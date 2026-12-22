"""Resolve the optional agent and skill catalog independently of Studio's code."""

from __future__ import annotations

import os
from pathlib import Path


def content_root(studio_root: Path) -> Path | None:
    """Return the separate installed catalog or no content.

    ``studio_root`` is retained for callers that also support source checkouts;
    Studio itself never supplies catalog content.
    """
    _ = studio_root
    override = os.environ.get("DREAM_STUDIO_CATALOG_ROOT")
    if override:
        root = Path(override).expanduser().resolve()
        if not (root / "packs.yaml").is_file() or not (root / "canonical" / "skills").is_dir():
            raise FileNotFoundError(f"DREAM_STUDIO_CATALOG_ROOT is not a catalog checkout: {root}")
        return root

    try:
        from dream_catalog.catalog import catalog_root
    except ModuleNotFoundError as exc:
        if exc.name not in {"dream_catalog", "dream_catalog.catalog"}:
            raise
    else:
        return catalog_root()

    return None


def catalog_path(root: Path, relative_path: Path) -> Path:
    """Resolve a catalog file without allowing metadata to read outside the catalog."""
    resolved_root = root.resolve()
    resolved_path = (resolved_root / relative_path).resolve()
    if not resolved_path.is_relative_to(resolved_root):
        raise ValueError("Catalog path escapes the catalog root")
    return resolved_path
