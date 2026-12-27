"""Error telemetry — local-first, no external services.

Dream Studio does not phone home. Crashes and errors are surfaced to the
the local log only. Sentry (removed in Phase 18.1.12) is not used.
"""

from __future__ import annotations


def init_sentry() -> None:
    """No-op. Sentry was removed in Phase 18.1.12."""


def capture_exception(exc: BaseException) -> None:
    """No-op. Errors are not sent to external services."""
