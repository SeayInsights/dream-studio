"""Fires-tests for three `pin-tests` pins that hold a document, a boundary or an inventory.

Each node plants the drift the pin exists to catch (a temporary copy of the pinned input
changed, or the pinned source patched to the drifted answer), calls the pin's OWN test
function, and requires it to FAIL naming the drift.

    pin:tests/unit/test_rust_docs_agree.py
    pin:tests/unit/test_repo_publication_readiness.py
    pin:tests/unit/test_python_inventory.py
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from core.gates import cutover_counts as cc
from core.gates import python_inventory as pi
from tests.unit import test_python_inventory as inventory_pin
from tests.unit import test_repo_publication_readiness as readiness_pin
from tests.unit import test_rust_docs_agree as docs_pin

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_a_document_stating_a_count_the_code_no_longer_produces_fails_the_rust_docs_pin(
    tmp_path, monkeypatch
):
    """Drift: a command was added and ``cutover_counts --write`` was not run, so the README
    still states the old leaf count. The pin is pointed at a copy of the two documents."""
    for name in cc.DOCUMENTS:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / name, tmp_path / name)
    shutil.copytree(
        REPO_ROOT / "rust", tmp_path / "rust", dirs_exist_ok=True, ignore=docs_pin._ignore_build
    )
    counts = cc.compute()
    readme = tmp_path / "rust" / "README.md"
    original = readme.read_text(encoding="utf-8")
    stale = original.replace(
        f"<!-- cc:leaves -->{counts['leaves']}<!-- /cc -->", "<!-- cc:leaves -->150<!-- /cc -->", 1
    )
    assert stale != original, "the figure the test edits is not in the document"
    readme.write_text(stale, encoding="utf-8")
    monkeypatch.setattr(docs_pin, "_REPO", tmp_path)

    with pytest.raises(AssertionError, match=r"differ from the code"):
        docs_pin.test_documents_state_the_numbers_the_code_produces()


def test_a_tracked_runtime_database_fails_the_publication_readiness_pin(monkeypatch):
    """Drift: a runtime database becomes tracked, so the public repository is no longer safe to
    publish. The pin's own call is given that tracked set in place of ``git ls-files``."""
    real = readiness_pin.build_repo_publication_readiness
    packets = []

    def with_a_tracked_database(root):
        packets.append(
            real(
                root,
                tracked_files=["README.md", "LICENSE", ".dream-studio/state/studio.db"],
                history_paths=[],
                ignored_status=readiness_pin._IGNORED_CLEAN,
            )
        )
        return packets[-1]

    monkeypatch.setattr(readiness_pin, "build_repo_publication_readiness", with_a_tracked_database)

    with pytest.raises(AssertionError, match=r"assert False is True"):
        readiness_pin.test_publication_readiness_accepts_current_repo_public_boundary()
    assert packets[0]["current_tracked_tree_publication_safe"] is False
    assert (
        "current_tracked_tree_not_publication_safe"
        in readiness_pin.validate_repo_publication_readiness(packets[0])
    )


def test_a_committed_inventory_that_differs_from_a_fresh_run_fails_the_python_inventory_pin(
    tmp_path, monkeypatch
):
    """Drift: a Python file was added and ``python_inventory --write`` was not run, so the
    committed shards are stale. The pin is pointed at a copy of the shards with one row removed."""
    fresh = pi.full(REPO_ROOT)
    shards = pi.dumps_shards(fresh)
    victim = sorted(shards)[0]
    for name, text in shards.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="")
    monkeypatch.setattr(inventory_pin, "REPO", tmp_path)
    assert pi.read_shards(tmp_path) == shards  # control: the copy is what a fresh run writes

    lines = shards[victim].splitlines(keepends=True)
    assert len(lines) > 2, "the shard to damage has no row to remove"
    (tmp_path / victim).write_text(
        "".join(lines[:1] + lines[2:]), encoding="utf-8", newline=""
    )  # the header stays; the first row goes

    with pytest.raises(AssertionError, match=r"shards are stale"):
        inventory_pin.test_the_committed_shards_equal_a_fresh_run(fresh)


def test_a_registered_event_type_whose_emit_became_a_mention_fails_the_python_inventory_pin(
    monkeypatch,
):
    """Drift: the one call that emitted ``work_order.verified`` is rewritten to take its name from a
    variable and the old name stays behind in the docstring. DEF-61's guard counted the docstring
    as a producer and stayed green; the pin must now name the type as having no producer."""
    path = "core/work_orders/verify_persist.py"
    files = inventory_pin._tracked_event_sources()
    original = files[path]
    drifted = original.replace(
        'event_type="work_order.verified",',
        "event_type=_NAME,  # was work_order.verified",
    ).replace('"""', '"""Emits "work_order.verified". ', 1)
    assert original.count('event_type="work_order.verified",') == 1, "the plant missed"
    files[path] = drifted
    monkeypatch.setattr(inventory_pin, "_tracked_event_sources", lambda: files)

    with pytest.raises(AssertionError, match=r"no producer and no reason.*work_order\.verified"):
        inventory_pin.test_every_registered_event_type_has_a_producer_or_a_named_reason()
