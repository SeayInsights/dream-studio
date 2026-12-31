"""event_writer sessions group: the session-end analyzers.

WO-GF-PROJECTION-ENGINE: split from ``core/event_store/event_writer.py``.
LANDMINE #2 (3 of 4): tests read this file's source text to assert the
session-end analyzer hooks (FrictionSignalHarvester, GapClassifier,
RetroactiveValidator) are wired in and fail-open. ``insert_session`` and ``end_session``
had no caller outside the tests (DEF-75) and are gone with the ``system.session.recorded`` /
``system.session.closed`` events only they emitted.
"""

from __future__ import annotations
from collections.abc import Sequence

from .connection import get_connection


def run_session_end_analyzers(session_ids: Sequence[str], *, pattern_analysis: bool = True) -> None:
    """The learning-loop analyzers that follow a session close (Phases 19.2-19.5).

    NOT SAFE TO CALL FROM A HOOK. They used to run inline at the end of the session-close
    writer (``end_session``, removed in DEF-75), which the Stop hook called, under a comment
    that said "non-blocking". The comment described the failure handling (each block
    is fail-open) and was read as a promise about latency. It is not one:
    The workflow-pattern analyzer runs a ``json_extract`` over every row of the events
    table (525k rows, a 1.5 GB database) and was measured past three minutes. Claude
    Code waits for the Stop hook, so every turn ended with a hang, and because the
    session sentinel was written only after the close returned, a killed run left
    no marker and the next turn started the same scan again.

    Nothing calls this today: no ``on-session-end`` worker or ``--analyze`` entry point
    exists, and a caller must run it off the hook path. Order is part of the contract and is pinned by a test: the
    harvester feeds the classifier, the classifier feeds the pattern analyzer, and the
    validator reads what the session produced.

    Every block stays fail-open, so one analyzer failing never stops the next.
    ``pattern_analysis=False`` skips the global scan; it is not per-session, so a
    worker draining several sessions runs it once, not once each.
    """
    for session_id in session_ids:
        # Session-end friction signal harvest (Phase 19.2).
        try:
            from projections.core.analyzers.friction_signals import FrictionSignalHarvester

            _hconn = get_connection()
            try:
                harvester = FrictionSignalHarvester(_hconn, session_id=session_id)
                harvester.harvest()
            finally:
                _hconn.close()
        except Exception:
            pass

        # Session-end gap classification (Phase 19.3).
        # Runs after harvester; classifies newly-captured signals.
        try:
            from projections.core.analyzers.gap_classifier import GapClassifier

            _gconn = get_connection()
            try:
                classifier = GapClassifier(_gconn, session_id=session_id)
                classifier.classify_all()
            finally:
                _gconn.close()
        except Exception:
            pass

    # Session-end workflow pattern analysis (Phase 19.4).
    # Detects skill co-occurrence patterns across ALL sessions and upserts to
    # ds_workflow_pattern_signals. Runs after gap classification so the current
    # sessions' friction signals are already captured.
    if pattern_analysis:
        try:
            from projections.core.analyzers.workflow_patterns import WorkflowPatternAnalyzer

            _pconn = get_connection()
            try:
                analyzer = WorkflowPatternAnalyzer(_pconn)
                analyzer.analyze()
            finally:
                _pconn.close()
        except Exception:
            pass

    for session_id in session_ids:
        # Session-end retroactive validation (Phase 19.5).
        # Increments past_wo_count for experimental extensions whose skills ran
        # this session; triggers full validation when count crosses 5.
        try:
            from core.expansion.validation import RetroactiveValidator

            _vconn = get_connection()
            try:
                validator = RetroactiveValidator(_vconn)
                validator.increment_for_session(session_id=session_id)
            finally:
                _vconn.close()
        except Exception:
            pass
