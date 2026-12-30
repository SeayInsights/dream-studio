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
    committed inventory is stale. The pin is pointed at a copy with one row removed."""
    import json

    committed = json.loads((REPO_ROOT / pi.INVENTORY).read_text(encoding="utf-8"))
    committed["rows"] = committed["rows"][1:]
    stale = tmp_path / pi.INVENTORY
    stale.parent.mkdir(parents=True)
    stale.write_text(pi.dumps(committed), encoding="utf-8")
    monkeypatch.setattr(inventory_pin, "REPO", tmp_path)

    with pytest.raises(AssertionError, match=r"inventory\.json is stale"):
        inventory_pin.test_the_committed_inventory_equals_a_fresh_run(pi.full(REPO_ROOT))
