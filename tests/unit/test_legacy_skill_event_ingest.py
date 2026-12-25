"""Historical skill events remain validated during ingestion."""

from __future__ import annotations

import json

NOW = "2026-05-16T00:00:00+00:00"


def _make_skill_event(skill_id: str, event_id: str = "evt-skill-1") -> dict:
    return {
        "event_id": event_id,
        "event_type": "skill.invoked",
        "timestamp": NOW,
        "schema_version": 1,
        "skill_id": skill_id,
        "invocation_mode": "direct",
        "payload": {"skill_specifier": "core:build"},
    }


def test_ingestor_rejects_skill_id_with_slash(tmp_path):
    from spool.ingestor import ingest
    from spool.states import ensure_dirs
    from spool.writer import write_event

    ensure_dirs(tmp_path)
    db_path = tmp_path / "test.db"
    event = _make_skill_event("ds-core/build")
    write_event(event, root=tmp_path)

    result = ingest(root=tmp_path, db_path=db_path)
    assert result.failed == 1
    assert result.processed == 0

    reason_files = list((tmp_path / "failed" / "reasons").glob("*.reason.json"))
    assert len(reason_files) == 1
    reason_data = json.loads(reason_files[0].read_text(encoding="utf-8"))
    assert reason_data["reason"] == "malformed_skill_id"


def test_ingestor_rejects_skill_id_without_ds_prefix(tmp_path):
    from spool.ingestor import ingest
    from spool.states import ensure_dirs
    from spool.writer import write_event

    ensure_dirs(tmp_path)
    db_path = tmp_path / "test.db"
    event = _make_skill_event("core:build", event_id="evt-skill-2")
    write_event(event, root=tmp_path)

    result = ingest(root=tmp_path, db_path=db_path)
    assert result.failed == 1
    assert result.processed == 0

    reason_files = list((tmp_path / "failed" / "reasons").glob("*.reason.json"))
    assert len(reason_files) == 1
    reason_data = json.loads(reason_files[0].read_text(encoding="utf-8"))
    assert reason_data["reason"] == "malformed_skill_id"
