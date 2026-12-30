"""Fires-tests for six exact-set contract pins: each pin must FAIL when its pinned thing drifts.

The pins run in the ``pin-tests`` pre-push gate. Each one asserts on the real tree, and a pin
that passes on the real tree cannot by itself be told from a pin that asserts nothing. Every
test below builds the drift in a temporary copy of the pinned input (or patches the pinned
source to the drifted answer) and calls the pin's OWN test function, which must raise
``AssertionError`` naming the drift. Neutralise the pin's assertion and the planted drift
sails through, which is what the mutation run of each of these proved.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from core.config.sqlite_bootstrap import bootstrap_database, latest_migration_version
from core.projections.work_order_projection import WorkOrderProjection
from tests.unit import test_duckdb_business_schema as duckdb_pin
from tests.unit import test_schema_debt_doc as debt_pin
from tests.unit import test_schema_tombstones as tombstone_pin
from tests.unit import test_seam_payload_to_projection as seam_pin
from tests.unit import test_state_contract_boundaries as contract_pin
from tests.unit import test_task_status_vocabulary as status_pin


def test_the_duckdb_schema_pin_fails_when_a_wrong_scope_business_table_is_created(
    tmp_path, monkeypatch
):
    real = duckdb_pin.ensure_analytics_schema

    def drifted(conn):
        real(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS duckdb_projects (project_id VARCHAR)")

    monkeypatch.setattr(duckdb_pin, "ensure_analytics_schema", drifted)
    pin = duckdb_pin.TestAnalyticsSchema()

    for check in (pin.test_no_wrong_scope_business_tables, pin.test_schema_idempotent):
        fresh = tmp_path / check.__name__
        fresh.mkdir()
        with pytest.raises(AssertionError, match="duckdb_projects"):
            check(fresh)


def test_the_schema_debt_pin_fails_when_the_latest_migration_has_no_entry(tmp_path, monkeypatch):
    latest = latest_migration_version()
    # The real document with every line that speaks of the latest migration removed: a
    # migration merged without its dated review entry.
    lines = debt_pin.DOC.read_text(encoding="utf-8").splitlines()
    kept = [line for line in lines if not re.search(rf"\b{latest}\b", line)]
    assert len(kept) < len(lines), "the real document never mentions the latest migration"
    drifted = tmp_path / "aspirational-schema-debt.md"
    drifted.write_text("\n".join(kept) + "\n", encoding="utf-8")
    monkeypatch.setattr(debt_pin, "DOC", drifted)

    with pytest.raises(AssertionError, match=rf"migration {latest}"):
        debt_pin.test_schema_debt_doc_mentions_latest_migration()


def test_the_tombstone_pin_fails_when_production_code_recreates_a_dropped_table(
    tmp_path, monkeypatch
):
    name = sorted(
        set(tombstone_pin.TOMBSTONED_TABLES) - set(tombstone_pin.TOMBSTONE_CREATOR_EXCEPTIONS)
    )[0]
    planted = tmp_path / "core" / "resurrect.py"
    planted.parent.mkdir(parents=True)
    planted.write_text(
        f'conn.execute("CREATE TABLE IF NOT EXISTS {name} (id TEXT)")\n', encoding="utf-8"
    )
    monkeypatch.setattr(tombstone_pin, "REPO_ROOT", tmp_path)

    with pytest.raises(AssertionError) as refused:
        tombstone_pin.test_no_production_creator_for_tombstones()

    assert name in str(refused.value) and "resurrect.py" in str(refused.value)


def test_the_state_contract_pin_fails_when_a_projection_writes_a_table_it_does_not_own(
    tmp_path, monkeypatch
):
    rogue = tmp_path / "core" / "projections" / "rogue.py"
    rogue.parent.mkdir(parents=True)
    rogue.write_text(
        'conn.execute("INSERT INTO business_work_orders (work_order_id) VALUES (?)", (1,))\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(contract_pin, "REPO_ROOT", tmp_path)

    with pytest.raises(AssertionError) as refused:
        contract_pin.test_projection_writers_only_touch_projection_owned_tables()

    assert "business_work_orders" in str(refused.value), str(refused.value)


def test_the_seam_pin_fails_when_the_projection_stops_storing_a_payload_key(tmp_path, monkeypatch):
    real = WorkOrderProjection.handle

    def forgetful(self, event, conn):
        real(self, event, conn)
        conn.execute("UPDATE business_work_orders SET description = NULL")

    monkeypatch.setattr(WorkOrderProjection, "handle", forgetful)
    db_path = tmp_path / "studio.db"
    bootstrap_database(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        with pytest.raises(AssertionError, match="description"):
            seam_pin.test_the_emitter_and_the_projection_agree_on_every_payload_key(conn)
    finally:
        conn.close()


def test_the_task_status_pin_fails_when_the_inline_status_literal_comes_back(tmp_path, monkeypatch):
    mutations = tmp_path / "core" / "work_orders" / "mutations.py"
    mutations.parent.mkdir(parents=True)
    mutations.write_text(
        "from core.work_orders.task_status import TASK_DONE_STATUSES\n"
        "SQL = \"status NOT IN ('complete', 'cancelled')\"\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(status_pin, "REPO_ROOT", tmp_path)

    with pytest.raises(AssertionError, match="inline literal is back"):
        status_pin.test_mark_task_done_no_longer_spells_the_vocabulary_inline()
