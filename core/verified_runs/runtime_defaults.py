"""Default contained runtime for verified runs on the current host."""

from __future__ import annotations

import os


def default_isolation_backend(platform_name: str | None = None) -> str:
    """Use WSL on Windows and Docker on hosts where WSL is unavailable."""
    if platform_name is None:
        platform_name = os.name
    return "wsl" if platform_name == "nt" else "docker"


DEFAULT_ISOLATION_BACKEND = default_isolation_backend()
