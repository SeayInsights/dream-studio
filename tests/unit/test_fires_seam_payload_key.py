"""Fires-test: an emitter payload key the projection does not persist is refused by the seam test.

Rule ``a-payload-key-must-reach-its-projection``. The guard is
``test_seam_payload_to_projection.test_the_emitter_and_the_projection_agree_on_every_payload_key``,
which derives the key set from the emitter by parsing it and runs the REAL ``WorkOrderProjection``
against a bootstrapped schema. On today's tree the emitter and the projection agree, so that test
passing proves nothing about whether it can refuse. This plants the violation: a copy of the
emitter whose ``create_work_order`` payload carries one more key, which no column of
``business_work_orders`` stores. The guard, pointed at that copy, must raise and name the key.
Neutralise the guard's ``lost`` comparison and the planted key sails through.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from core.config.sqlite_bootstrap import bootstrap_database
from tests.unit import test_seam_payload_to_projection as seam

_PLANTED_KEY = "planted_unpersisted_key"


def _emitter_with_an_extra_payload_key(tmp_path: Path) -> Path:
    source = seam.EMITTER_PATH.read_text(encoding="utf-8")
    needle = "        _payload: dict[str, Any] = {\n"
    # create_work_order is the second function building a `_payload` dict literal.
    first = source.index(needle)
    at = source.index(needle, first + 1)
    planted = (
        source[:at] + needle + f'            "{_PLANTED_KEY}": "x",\n' + source[at + len(needle) :]
    )
    assert planted != source
    copy = tmp_path / "mutations_with_a_planted_key.py"
    copy.write_text(planted, encoding="utf-8")
    return copy


@pytest.fixture
def authority(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "studio.db"
    bootstrap_database(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def test_an_emitter_key_the_projection_drops_is_refused_by_name(tmp_path, monkeypatch, authority):
    planted = _emitter_with_an_extra_payload_key(tmp_path)
    monkeypatch.setattr(seam, "EMITTER_PATH", planted)
    assert _PLANTED_KEY in seam._emitter_payload_keys(), "the plant did not reach the parser"

    with pytest.raises(AssertionError) as refused:
        seam.test_the_emitter_and_the_projection_agree_on_every_payload_key(authority)

    assert _PLANTED_KEY in str(refused.value), str(refused.value)


def test_the_same_seam_test_accepts_the_untouched_emitter(authority):
    """Negative control: without it the refusal above could be a seam test that always fails."""
    seam.test_the_emitter_and_the_projection_agree_on_every_payload_key(authority)
