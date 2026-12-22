"""T2 (WO-BLAST-RADIUS-GATE): nothing-left-hanging detectors.

Each test models one of the three regressions that broke main this milestone and
asserts the matching detector flags it, with a negative control proving the
detector does not fire on an unrelated change.
"""

from __future__ import annotations

from pathlib import Path

from core.gates.hanging_detectors import (
    detect_changed_signature_callers,
    detect_stale_removed_symbol_tests,
    detect_unowned_table_writes,
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_detects_stale_removed_symbol_test(tmp_path: Path) -> None:
    """#347 class: a test asserts an HTML id the diff removed and did not re-add."""
    repo = tmp_path
    # Stale test still asserting the removed id.
    _write(
        repo / "tests" / "unit" / "test_dash_surface.py",
        "def test_surface():\n"
        "    html = open('dashboard.html').read()\n"
        "    assert 'id=\"shared-intel-section\"' in html\n",
    )
    # Unrelated test — must NOT be flagged.
    _write(
        repo / "tests" / "unit" / "test_other.py",
        "def test_other():\n    assert 'still-present-widget' is not None\n",
    )
    diff = (
        "diff --git a/projections/frontend/dashboard.html b/projections/frontend/dashboard.html\n"
        "--- a/projections/frontend/dashboard.html\n"
        "+++ b/projections/frontend/dashboard.html\n"
        "@@ -1,2 +1,2 @@\n"
        '-      <section id="shared-intel-section">old</section>\n'
        "+      <section>new</section>\n"
    )

    findings = detect_stale_removed_symbol_tests(diff, repo_root=repo)
    flagged = {(f["path"], f["symbol"]) for f in findings}
    assert (
        "tests/unit/test_dash_surface.py",
        "shared-intel-section",
    ) in flagged, f"stale removed-symbol test not flagged; got {flagged}"
    assert all(
        f["path"] != "tests/unit/test_other.py" for f in findings
    ), "unrelated test must not be flagged"


def test_migrated_catalog_content_is_not_a_removed_studio_symbol(tmp_path: Path) -> None:
    _write(tmp_path / "tests/unit/test_page.py", "def test_page():\n    assert 'hero'\n")
    diff = (
        "diff --git a/canonical/skills/website/guide.md b/canonical/skills/website/guide.md\n"
        "--- a/canonical/skills/website/guide.md\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        '-<section id="hero">example</section>\n'
    )
    assert detect_stale_removed_symbol_tests(diff, repo_root=tmp_path) == []


def test_nested_worktree_does_not_hide_a_removed_studio_symbol(tmp_path: Path) -> None:
    _write(
        tmp_path / ".claude/worktrees/agent/core/svc.py",
        "def removed_func():\n    return 1\n",
    )
    _write(
        tmp_path / "tests/unit/test_svc.py",
        "def test_svc():\n    core.svc.removed_func()\n",
    )
    diff = (
        "diff --git a/core/svc.py b/core/svc.py\n"
        "--- a/core/svc.py\n"
        "+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n"
        "-def removed_func():\n"
        "-    return 1\n"
    )
    findings = detect_stale_removed_symbol_tests(diff, repo_root=tmp_path)
    assert any(f["symbol"] == "removed_func" for f in findings)


def test_changed_test_fixture_is_not_a_studio_api_change(tmp_path: Path) -> None:
    _write(tmp_path / "tests/unit/test_other.py", "def test_other():\n    broken(1)\n")
    diff = (
        "diff --git a/tests/unit/test_fixture.py b/tests/unit/test_fixture.py\n"
        "--- a/tests/unit/test_fixture.py\n"
        "+++ b/tests/unit/test_fixture.py\n"
        "@@ -1 +1 @@\n"
        "-def broken(value):\n"
        "+def broken(value, catalog_pack):\n"
    )
    assert detect_changed_signature_callers(diff, repo_root=tmp_path) == []


def test_stale_symbol_ignores_deleted_test_data_literals(tmp_path: Path) -> None:
    """WO d3221b4d: deleting a dead file whose fixture-like string literals coincide
    with an unchanged test's fixtures must NOT flag that test.

    A bare quoted-string literal is not a removed API symbol; only definitions and
    HTML/JS attribute ids are. Without this, large dead-code deletions flood the gate.
    """
    repo = tmp_path
    # An unchanged test that uses 'token-1' / 'sess-1' as its own fixture data.
    _write(
        repo / "tests" / "unit" / "test_ingest.py",
        "def test_ingest():\n"
        "    rows = [{'id': 'token-1'}, {'session': 'sess-1'}]\n"
        "    assert rows[0]['id'] == 'token-1'\n",
    )
    # The diff DELETES a dead non-test source file whose sample data used the same
    # literals (e.g. a removed backfill script) — they are not API symbols.
    diff = (
        "diff --git a/scripts/backfill_components.py b/scripts/backfill_components.py\n"
        "--- a/scripts/backfill_components.py\n"
        "+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n"
        "-    sample = {'id': 'token-1', 'session': 'sess-1'}\n"
        "-    return sample\n"
    )

    findings = detect_stale_removed_symbol_tests(diff, repo_root=repo)
    assert not findings, f"deleted test-data literals must not flag tests; got {findings}"


def test_stale_symbol_flags_dotted_patch_target(tmp_path: Path) -> None:
    """WO d3221b4d (recall): a removed def referenced as a DOTTED string target
    (mock.patch("mod.removed_func")) is still genuinely stale and must flag —
    even though it lives inside a string literal."""
    repo = tmp_path
    _write(
        repo / "tests" / "unit" / "test_patches.py",
        "from unittest import mock\n\n"
        "def test_it():\n"
        "    with mock.patch('core.svc.removed_func') as m:\n"
        "        m.return_value = 1\n",
    )
    diff = (
        "diff --git a/core/svc.py b/core/svc.py\n"
        "--- a/core/svc.py\n"
        "+++ b/core/svc.py\n"
        "@@ -1,2 +1,1 @@\n"
        "-def removed_func():\n"
        "-    return 1\n"
        "+pass\n"
    )

    findings = detect_stale_removed_symbol_tests(diff, repo_root=repo)
    flagged = {(f["path"], f["symbol"]) for f in findings}
    assert (
        "tests/unit/test_patches.py",
        "removed_func",
    ) in flagged, f"dotted patch-target of a removed def must be flagged; got {flagged}"


def test_detects_changed_signature_caller(tmp_path: Path) -> None:
    """#353 class: a function gains a parameter; an un-updated caller still references it."""
    repo = tmp_path
    # Caller outside the diff that still references the function.
    _write(
        repo / "tests" / "unit" / "test_handoff_authority.py",
        "from unittest.mock import patch\n\n"
        "def test_calls_writer():\n"
        "    with patch('control.context.monitor._write_handoff_packet_to_db') as m:\n"
        "        _write_handoff_packet_to_db('sess-001', tmp_path)\n"
        "        m.assert_called_once_with('sess-001', tmp_path)\n",
    )
    # Unrelated module referencing a different, unchanged function.
    _write(
        repo / "core" / "unrelated.py",
        "def caller():\n    return some_other_function(1)\n",
    )
    diff = (
        "diff --git a/control/context/monitor.py b/control/context/monitor.py\n"
        "--- a/control/context/monitor.py\n"
        "+++ b/control/context/monitor.py\n"
        "@@ -10,1 +10,1 @@\n"
        "-def _write_handoff_packet_to_db(session_id, cwd):\n"
        "+def _write_handoff_packet_to_db(session_id, cwd, handoff_path=None):\n"
    )

    findings = detect_changed_signature_callers(diff, repo_root=repo)
    flagged = {f["path"] for f in findings}
    assert (
        "tests/unit/test_handoff_authority.py" in flagged
    ), f"un-updated caller of changed signature not flagged; got {flagged}"
    assert "core/unrelated.py" not in flagged, "unrelated module must not be flagged"


def test_an_import_alias_to_a_different_symbol_is_not_flagged(tmp_path: Path) -> None:
    """WO-COLLECTORS false positive: scripts/dashboard_smoke_harness.py imports the
    UNRELATED core.analytics.duckdb_store.connect_analytics and renames it locally to
    _connect_analytics, purely coincidentally sharing a name with the
    _connect_analytics wrapper defined (and changed) in
    projections/api/routes/analytics.py. _definition_modules only counts `def`s, so
    a same-named import ALIAS -- which has no `def` at all -- was invisible to the
    ambiguity check, and the bare-name match wrongly attributed the alias's call to
    the changed wrapper."""
    repo = tmp_path
    # A caller that imports a DIFFERENT origin symbol and aliases it to the same
    # local name as the changed function -- not a real caller of the changed one.
    _write(
        repo / "scripts" / "harness.py",
        "from core.analytics.duckdb_store import connect_analytics as _connect_analytics\n\n"
        "def run():\n    return _connect_analytics(read_only=False)\n",
    )
    # A genuine caller of the ACTUALLY-changed function, via its own bare name (no
    # alias) -- must still be flagged.
    _write(
        repo / "projections" / "real_caller.py",
        "from projections.api.routes.analytics import _connect_analytics\n\n"
        "def run():\n    return _connect_analytics()\n",
    )
    diff = (
        "diff --git a/projections/api/routes/analytics.py b/projections/api/routes/analytics.py\n"
        "--- a/projections/api/routes/analytics.py\n"
        "+++ b/projections/api/routes/analytics.py\n"
        "@@ -24,1 +24,1 @@\n"
        "-def _connect_analytics():\n"
        "+def _connect_analytics(analytics_db_path):\n"
    )

    findings = detect_changed_signature_callers(diff, repo_root=repo)
    flagged = {f["path"] for f in findings}
    assert (
        "scripts/harness.py" not in flagged
    ), f"an import alias to a different origin symbol must not be flagged; got {flagged}"
    assert (
        "projections/real_caller.py" in flagged
    ), f"a genuine un-updated caller of the changed symbol must still be flagged; got {flagged}"


def test_detects_unowned_table_write(tmp_path: Path) -> None:
    """#354 class: the diff adds a write to a table another unchanged module also writes."""
    repo = tmp_path
    # Pre-existing writer of token_usage_records (the old owner).
    _write(
        repo / "core" / "telemetry" / "execution_spine.py",
        "def record():\n" '    conn.execute("INSERT INTO token_usage_records (id) VALUES (1)")\n',
    )
    # A table written only by the changed file (control — must NOT be flagged).
    _write(
        repo / "core" / "telemetry" / "lonely.py",
        "def noop():\n    return None\n",
    )
    diff = (
        "diff --git a/core/projections/token_projection.py b/core/projections/token_projection.py\n"
        "--- a/core/projections/token_projection.py\n"
        "+++ b/core/projections/token_projection.py\n"
        "@@ -1,1 +1,3 @@\n"
        '+    conn.execute("INSERT INTO token_usage_records (id) VALUES (2)")\n'
        '+    conn.execute("INSERT INTO sole_owner_table (id) VALUES (3)")\n'
    )

    findings = detect_unowned_table_writes(diff, repo_root=repo)
    by_symbol = {f["symbol"]: f for f in findings}
    assert (
        "token_usage_records" in by_symbol
    ), f"duplicate-writer table not flagged; got {list(by_symbol)}"
    assert (
        "core/telemetry/execution_spine.py" in by_symbol["token_usage_records"]["message"]
    ), "finding should name the conflicting writer"
    assert "sole_owner_table" not in by_symbol, "a table with a single writer must not be flagged"


def test_unowned_table_write_skips_relocation_within_diff(tmp_path: Path) -> None:
    """God File Cleanup: a facade split relocates a write from A to a new sibling B.

    The write is REMOVED from the facade (ds_learn.py) and ADDED to a new sibling
    (ds_learn_activation.py) in the same diff. Another unchanged module also writes
    the table (a legitimate multi-writer authority table), but the repo-wide writer
    set does not grow — so B must NOT be flagged. A genuinely-new write to the same
    table (added, not removed anywhere) MUST still flag.
    """
    repo = tmp_path
    # Another unchanged runtime writer of the (multi-writer) table.
    _write(
        repo / "core" / "expansion" / "capability.py",
        'def promote():\n    conn.execute("UPDATE ds_user_extensions SET status=? WHERE id=?", (s, i))\n',
    )
    # Post-split working tree: the facade no longer writes; the sibling does.
    _write(
        repo / "interfaces" / "cli" / "ds_learn.py",
        "from interfaces.cli.ds_learn_activation import cmd_confirm  # facade\n",
    )
    _write(
        repo / "interfaces" / "cli" / "ds_learn_activation.py",
        'def cmd_confirm():\n    conn.execute("UPDATE ds_user_extensions SET status=? WHERE id=?", (s, i))\n',
    )
    # Diff: write removed from the facade, added to the new sibling (relocation).
    diff = (
        "diff --git a/interfaces/cli/ds_learn.py b/interfaces/cli/ds_learn.py\n"
        "--- a/interfaces/cli/ds_learn.py\n"
        "+++ b/interfaces/cli/ds_learn.py\n"
        "@@ -1,2 +1,1 @@\n"
        '-    conn.execute("UPDATE ds_user_extensions SET status=? WHERE id=?", (s, i))\n'
        "+from interfaces.cli.ds_learn_activation import cmd_confirm  # facade\n"
        "diff --git a/interfaces/cli/ds_learn_activation.py b/interfaces/cli/ds_learn_activation.py\n"
        "--- /dev/null\n"
        "+++ b/interfaces/cli/ds_learn_activation.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def cmd_confirm():\n"
        '+    conn.execute("UPDATE ds_user_extensions SET status=? WHERE id=?", (s, i))\n'
    )
    findings = detect_unowned_table_writes(diff, repo_root=repo)
    assert all(
        f["symbol"] != "ds_user_extensions" for f in findings
    ), f"relocated write (removed from facade, added to sibling) must not flag; got {findings}"

    # Control: a genuinely-new write, not removed anywhere in the diff, still flags.
    diff_new = (
        "diff --git a/interfaces/cli/ds_learn_activation.py b/interfaces/cli/ds_learn_activation.py\n"
        "--- /dev/null\n"
        "+++ b/interfaces/cli/ds_learn_activation.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def cmd_confirm():\n"
        '+    conn.execute("UPDATE ds_user_extensions SET status=? WHERE id=?", (s, i))\n'
    )
    findings_new = detect_unowned_table_writes(diff_new, repo_root=repo)
    assert any(
        f["symbol"] == "ds_user_extensions" for f in findings_new
    ), f"a genuinely-new competing write must still flag; got {findings_new}"


def test_stale_symbol_ignores_words_still_in_source(tmp_path: Path) -> None:
    """WO-BLAST-FALSEPOS: a removed line's common word still present in source → NO finding.

    Removing a line containing "failures" must not flag every test mentioning "failures"
    when "failures" still exists elsewhere in non-test source (the PR #374 false positive).
    """
    repo = tmp_path
    # Non-test source still uses the word "failures".
    _write(
        repo / "core" / "svc" / "mod.py",
        "def go(result):\n    return result['failures']\n",
    )
    # A test that merely mentions "failures".
    _write(
        repo / "tests" / "unit" / "test_mentions.py",
        "def test_x():\n    assert 'failures' in {'failures': []}\n",
    )
    # Diff removes a line containing "failures" (still present in mod.py).
    diff = (
        "diff --git a/core/svc/other.py b/core/svc/other.py\n"
        "--- a/core/svc/other.py\n"
        "+++ b/core/svc/other.py\n"
        "@@ -1,2 +1,1 @@\n"
        '-    payload = {"failures": items}\n'
        "+    payload = {}\n"
    )

    findings = detect_stale_removed_symbol_tests(diff, repo_root=repo)
    assert all(
        f["symbol"] != "failures" for f in findings
    ), f"'failures' still in source must not be flagged; got {findings}"


def test_unowned_table_write_skips_authority_tables(tmp_path: Path) -> None:
    """WO-BLAST-FALSEPOS: business_* authority tables are multi-writer; not flagged.

    business_work_orders is written by many work-order mutations by design; a new
    mutation that writes it must not be flagged against the others.
    """
    repo = tmp_path
    # Another legitimate writer of the authority table (the mutation layer).
    _write(
        repo / "core" / "work_orders" / "close.py",
        'def close():\n    conn.execute("UPDATE business_work_orders SET status=? WHERE id=?", (s, i))\n',
    )
    diff = (
        "diff --git a/core/work_orders/mutations.py b/core/work_orders/mutations.py\n"
        "--- a/core/work_orders/mutations.py\n"
        "+++ b/core/work_orders/mutations.py\n"
        "@@ -1,1 +1,2 @@\n"
        '+    conn.execute("UPDATE business_work_orders SET status=? WHERE id=?", (s, i))\n'
    )

    findings = detect_unowned_table_writes(diff, repo_root=repo)
    assert all(
        f["symbol"] != "business_work_orders" for f in findings
    ), f"authority table business_work_orders must not be flagged; got {findings}"


def test_unowned_table_write_skips_migration_ddl_and_one_time_tooling(tmp_path: Path) -> None:
    """Three-store docstore move: migration DDL and one-time CLI tooling are not
    runtime writers, so a runtime owner that shares a table with them must not be
    flagged. (ds_documents move: document_store.py vs 007_*.sql + migrate_*.py.)"""
    repo = tmp_path
    # Historical migration DDL/seed — NOT a runtime writer.
    _write(
        repo / "core" / "event_store" / "migrations" / "007_document_system.sql",
        "INSERT INTO ds_documents (doc_id) VALUES (1);\n",
    )
    # One-time data-migration utility — NOT a runtime writer.
    _write(
        repo / "interfaces" / "cli" / "migrate_docstore_to_files_db.py",
        'def migrate():\n    dst.execute("INSERT INTO ds_documents (doc_id) VALUES (?)", (1,))\n',
    )
    # The diff: the legitimate sole runtime writer adds the write.
    diff = (
        "diff --git a/core/storage/document_store.py b/core/storage/document_store.py\n"
        "--- a/core/storage/document_store.py\n"
        "+++ b/core/storage/document_store.py\n"
        "@@ -1,1 +1,2 @@\n"
        '+    c.execute("INSERT INTO ds_documents (doc_type) VALUES (?)", (t,))\n'
    )
    findings = detect_unowned_table_writes(diff, repo_root=repo)
    assert all(
        f["symbol"] != "ds_documents" for f in findings
    ), f"runtime owner sharing a table only with DDL/one-time tooling must not be flagged; got {findings}"

    # And the one-time migration script itself, when it is the diffed file, must
    # not be flagged as the offending path either.
    diff_migrate = (
        "diff --git a/interfaces/cli/migrate_docstore_to_files_db.py b/interfaces/cli/migrate_docstore_to_files_db.py\n"
        "--- a/interfaces/cli/migrate_docstore_to_files_db.py\n"
        "+++ b/interfaces/cli/migrate_docstore_to_files_db.py\n"
        "@@ -1,1 +1,2 @@\n"
        '+    dst.execute("INSERT INTO ds_documents (doc_id) VALUES (?)", (1,))\n'
    )
    findings_migrate = detect_unowned_table_writes(diff_migrate, repo_root=repo)
    assert (
        findings_migrate == []
    ), f"one-time migration script must not be flagged as an unowned writer; got {findings_migrate}"


def test_unowned_table_write_ignores_a_rust_cfg_test_fixture(tmp_path: Path) -> None:
    """PR #826 false positive: db.rs's own #[cfg(test)] fixture literally builds a
    throwaway SQLite DB with `INSERT INTO work_order_dependencies ...` to test a
    READ-ONLY query against -- this module was built entirely for Python, where a
    unit test always lives in a separate tests/*.py file _is_test_path already
    excludes, so it read Rust's inline #[cfg(test)] fixture exactly like a new
    production write."""
    repo = tmp_path
    _write(
        repo / "core" / "work_orders" / "ordering.py",
        'def bump():\n    conn.execute("INSERT INTO work_order_dependencies (a) VALUES (1)")\n',
    )
    diff = (
        "diff --git a/runtime/hooks/enforce-native/src/db.rs b/runtime/hooks/enforce-native/src/db.rs\n"
        "--- a/runtime/hooks/enforce-native/src/db.rs\n"
        "+++ b/runtime/hooks/enforce-native/src/db.rs\n"
        "@@ -1,1 +1,6 @@\n"
        "+pub fn next_created_work_order() {}\n"
        "+#[cfg(test)]\n"
        "+mod tests {\n"
        "+    fn fixture() {\n"
        "+        let sql = \"INSERT INTO work_order_dependencies VALUES ('a', 'b');\";\n"
        "+    }\n"
        "+}\n"
    )
    findings = detect_unowned_table_writes(diff, repo_root=repo)
    assert all(
        f["symbol"] != "work_order_dependencies" for f in findings
    ), f"a #[cfg(test)] fixture's own INSERT must not read as a new production write; got {findings}"


def test_unowned_table_write_still_catches_a_real_rust_write_before_cfg_test(
    tmp_path: Path,
) -> None:
    """The #[cfg(test)] strip must not blind this detector to a REAL write placed
    earlier in the same Rust file -- only content AT OR AFTER the marker is dropped."""
    repo = tmp_path
    _write(
        repo / "core" / "work_orders" / "ordering.py",
        'def bump():\n    conn.execute("INSERT INTO work_order_dependencies (a) VALUES (1)")\n',
    )
    diff = (
        "diff --git a/runtime/hooks/enforce-native/src/db.rs b/runtime/hooks/enforce-native/src/db.rs\n"
        "--- a/runtime/hooks/enforce-native/src/db.rs\n"
        "+++ b/runtime/hooks/enforce-native/src/db.rs\n"
        "@@ -1,1 +1,5 @@\n"
        "+pub fn write_something(conn: &Connection) {\n"
        '+    conn.execute("INSERT INTO work_order_dependencies (a,b) VALUES (?, ?)", []);\n'
        "+}\n"
        "+#[cfg(test)]\n"
        "+mod tests {}\n"
    )
    findings = detect_unowned_table_writes(diff, repo_root=repo)
    by_symbol = {f["symbol"]: f for f in findings}
    assert (
        "work_order_dependencies" in by_symbol
    ), f"a real write BEFORE the #[cfg(test)] marker must still be caught; got {findings}"


def test_unowned_table_write_ignores_an_incremental_edit_inside_an_existing_test_module(
    tmp_path: Path,
) -> None:
    """Round-6 review finding on PR #826: `_strip_rust_cfg_test` only worked
    because db.rs was WHOLLY NEW in that diff, so its `#[cfg(test)]` marker was
    itself an added line. An ordinary INCREMENTAL edit to an already-existing
    .rs file -- adding a new fixture inside a pre-existing `mod tests {}` block
    -- carries `#[cfg(test)]`/`mod tests {` as UNCHANGED CONTEXT, invisible to a
    diff-only scan of added lines, and reopens the exact false positive the
    first fix closed. This reproduces that shape: the diff's hunk shows the new
    fixture's INSERT as an added line with real context around it (not a
    wholly-new file), and the repo has the on-disk `.rs` file this gate must
    read to find the marker's true position."""
    repo = tmp_path
    _write(
        repo / "other_writer.py",
        'def bump():\n    conn.execute("INSERT INTO fake_table (a) VALUES (99)")\n',
    )
    _write(
        repo / "fakemod.rs",
        "fn production_write() {\n"
        "    // nothing\n"
        "}\n"
        "\n"
        "#[cfg(test)]\n"
        "mod tests {\n"
        "    #[test]\n"
        "    fn old_fixture() {\n"
        '        let _sql = "INSERT INTO fake_table (a) VALUES (1)";\n'
        "    }\n"
        "\n"
        "    #[test]\n"
        "    fn new_fixture() {\n"
        '        let _sql = "INSERT INTO fake_table (a) VALUES (2)";\n'
        "    }\n"
        "}\n",
    )
    diff = (
        "diff --git a/fakemod.rs b/fakemod.rs\n"
        "--- a/fakemod.rs\n"
        "+++ b/fakemod.rs\n"
        "@@ -1,11 +1,16 @@\n"
        " fn production_write() {\n"
        "     // nothing\n"
        " }\n"
        " \n"
        " #[cfg(test)]\n"
        " mod tests {\n"
        "     #[test]\n"
        "     fn old_fixture() {\n"
        '         let _sql = "INSERT INTO fake_table (a) VALUES (1)";\n'
        "     }\n"
        "+\n"
        "+    #[test]\n"
        "+    fn new_fixture() {\n"
        '+        let _sql = "INSERT INTO fake_table (a) VALUES (2)";\n'
        "+    }\n"
        " }\n"
    )
    findings = detect_unowned_table_writes(diff, repo_root=repo)
    assert all(
        f["symbol"] != "fake_table" for f in findings
    ), f"a new fixture added inside an EXISTING test module must not read as a new production write; got {findings}"


def test_a_symbol_named_only_in_prose_is_not_a_caller(tmp_path: Path) -> None:
    """A MENTION IS NOT A CALLER, and this blocked a real PR on two comments.

    `detect_changed_signature_callers` searched raw file text, so a comment naming a
    symbol counted as a reference to it. PR #691 failed on all three CI platforms because
    two files mentioned `conftest.guard_real_homedir` in prose -- for a pytest FIXTURE
    whose added `request` parameter pytest injects and no caller ever passes.

    The SQL detector in the same module already carried this lesson ("Match real SQL
    writes, not prose ... a false positive this gate caught on its own source"). One
    detector had learned it and the other had not.

    The real-caller case is asserted alongside, because narrowing a blocking gate is only
    correct if what it exists to catch still fails.
    """
    repo = tmp_path
    # Prose-only references: a comment, a string, and a docstring. None is a call.
    _write(
        repo / "tests" / "unit" / "test_mentions_only.py",
        "def test_something(tmp_path):\n"
        "    # conftest.guard_real_homedir checks that the DB is not under HOME\n"
        '    note = "guard_real_homedir will abort the session"\n'
        "    assert note\n",
    )
    _write(
        repo / "interfaces" / "cli" / "mentions_in_docstring.py",
        'def run():\n    """Uses a temp dir because guard_real_homedir asserts on HOME."""\n'
        "    return 1\n",
    )
    # A genuine caller, which must still be flagged.
    _write(
        repo / "tests" / "unit" / "test_real_caller.py",
        "def test_calls_it(tmp_path, monkeypatch):\n"
        "    guard_real_homedir(tmp_path, monkeypatch)\n",
    )
    diff = (
        "diff --git a/tests/conftest.py b/tests/conftest.py\n"
        "--- a/tests/conftest.py\n"
        "+++ b/tests/conftest.py\n"
        "@@ -206,1 +206,1 @@\n"
        "-def guard_real_homedir(tmp_path, monkeypatch):\n"
        "+def guard_real_homedir(tmp_path, monkeypatch, request):\n"
    )

    findings = detect_changed_signature_callers(diff, repo_root=repo)
    flagged = {f["path"] for f in findings}

    assert (
        "tests/unit/test_mentions_only.py" not in flagged
    ), f"a comment and a string were read as calls; got {flagged}"
    assert (
        "interfaces/cli/mentions_in_docstring.py" not in flagged
    ), f"a docstring was read as a call; got {flagged}"
    assert (
        "tests/unit/test_real_caller.py" in flagged
    ), f"narrowing the gate stopped it catching a real un-updated caller; got {flagged}"


def test_a_file_that_cannot_be_parsed_still_reports_its_references(tmp_path: Path) -> None:
    """The fallback fails SAFE.

    When a file will not tokenize, comments cannot be told from code -- and
    under-reporting a genuinely dangling caller is worse than tolerating the false
    positive that stripping would have avoided. So a syntax error falls back to searching
    the raw text.
    """
    repo = tmp_path
    _write(
        repo / "core" / "broken.py",
        "def f(:\n    guard_real_homedir(1)\n",
    )
    diff = (
        "diff --git a/tests/conftest.py b/tests/conftest.py\n"
        "--- a/tests/conftest.py\n"
        "+++ b/tests/conftest.py\n"
        "@@ -206,1 +206,1 @@\n"
        "-def guard_real_homedir(tmp_path, monkeypatch):\n"
        "+def guard_real_homedir(tmp_path, monkeypatch, request):\n"
    )
    flagged = {f["path"] for f in detect_changed_signature_callers(diff, repo_root=repo)}
    assert (
        "core/broken.py" in flagged
    ), "an unparseable file was silently treated as having no references"


def test_stale_symbol_ignores_instance_attribute_of_the_same_name(tmp_path: Path) -> None:
    """`self._targets` is not the module-level `_targets` the diff removed.

    Reported 2026-09-21 against tests/evals/test_database_grounding_evals.py, whose
    only use of the name is an instance attribute on a test helper class. Two
    unrelated symbols sharing a name is ordinary; treating that as a reference put
    four such findings in front of a push that had nothing to do with any of them.
    """
    repo = tmp_path
    _write(
        repo / "tests" / "unit" / "test_helper.py",
        "class Grounding:\n"
        "    def __init__(self, targets):\n"
        "        self._targets = list(targets)\n"
        "    def run(self):\n"
        "        return [t for t in self._targets]\n",
    )
    diff = (
        "diff --git a/core/svc.py b/core/svc.py\n"
        "--- a/core/svc.py\n"
        "+++ b/core/svc.py\n"
        "@@\n"
        "-def _targets(repo_root, spec):\n"
        "-    return []\n"
    )
    findings = detect_stale_removed_symbol_tests(diff, repo_root=repo)
    assert not findings, f"an instance attribute is not a reference; got {findings}"


def test_stale_symbol_ignores_a_path_segment_inside_a_string(tmp_path: Path) -> None:
    """`tests/unit/test_a.py` in captured pytest output references nothing.

    Reported 2026-09-21 against a fixture holding a literal pytest failure line.
    The file's only occurrence of the name is a path component inside a string, so
    there is no symbol there to be stale.
    """
    repo = tmp_path
    _write(
        repo / "tests" / "unit" / "test_output_fixture.py",
        "CAPTURED = (\n"
        '    "FAILED tests/unit/test_a.py::test_one - AssertionError\n"\n'
        ")\n"
        "def test_parses():\n"
        "    assert 'FAILED' in CAPTURED\n",
    )
    diff = (
        "diff --git a/core/svc.py b/core/svc.py\n"
        "--- a/core/svc.py\n"
        "+++ b/core/svc.py\n"
        "@@\n"
        "-def test_a():\n"
        "-    pass\n"
    )
    findings = detect_stale_removed_symbol_tests(diff, repo_root=repo)
    assert not findings, f"a path inside a string is not a reference; got {findings}"
