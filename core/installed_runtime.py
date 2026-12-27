"""Where Dream Studio keeps its source checkout and its local state."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONFIG_ENV = "DREAM_STUDIO_CONFIG"
SOURCE_ENV = "DREAM_STUDIO_SOURCE_ROOT"
HOME_ENV = "DREAM_STUDIO_HOME"
CONFIG_RELATIVE_PATH = "config/runtime.json"


@dataclass(frozen=True)
class InstalledRuntimePaths:
    """Resolved installed runtime paths."""

    source_root: Path
    dream_studio_home: Path

    @property
    def sqlite_path(self) -> Path:
        return self.dream_studio_home / "state" / "studio.db"


def resolve_installed_runtime_paths(
    *,
    source_root: str | Path | None = None,
    dream_studio_home: str | Path | None = None,
) -> InstalledRuntimePaths:
    """Resolve source/state paths without depending on the caller's cwd."""

    from core.config.paths import code_root, home_dir

    source = Path(source_root or os.environ.get(SOURCE_ENV) or code_root()).resolve()

    home = Path(dream_studio_home or os.environ.get(HOME_ENV) or home_dir()).resolve()
    return InstalledRuntimePaths(source_root=source, dream_studio_home=home)


def installed_runtime_model(
    *,
    source_root: str | Path | None = None,
    dream_studio_home: str | Path | None = None,
) -> dict[str, Any]:
    """Return the installed Dream Studio runtime model."""

    paths = resolve_installed_runtime_paths(
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    return {
        "model_name": "dream_studio_installed_runtime_model",
        "derived_view": True,
        "primary_authority": False,
        "source_build_location": str(paths.source_root),
        "user_local_state_location": str(paths.dream_studio_home),
        "canonical_sqlite_path": str(paths.sqlite_path),
        "global_command_surface": [
            "ds status",
            "ds validate",
            "ds doctor",
            "ds backup",
            "ds restore-check",
            "ds restore",
        ],
        "backup": "ds backup",
        "restore_check": "ds restore-check",
        "restore": "ds restore <backup> --execute",
        "source_state_separation": True,
        "live_db_write_authorized": False,
    }
