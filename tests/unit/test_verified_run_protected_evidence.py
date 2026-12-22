"""Adversarial checks for evidence that a wrapped provider cannot manufacture."""

from __future__ import annotations

from copy import deepcopy

from core.verified_runs.receipts import ProtectedReceipts


def test_forged_artifact_cannot_admit(tmp_path):
    store = ProtectedReceipts(tmp_path / "owner")
    fields = {
        "kind": "real_run",
        "work_order_id": "wo-1",
        "commit_sha": "a" * 40,
        "payload_sha256": "b" * 64,
    }
    forged = {**fields, "signature": "0" * 64}
    assert not store.verify(forged, **fields)

    genuine = store.issue(**fields)
    assert store.verify(genuine, **fields)
    for changed in (
        {"work_order_id": "wo-2"},
        {"commit_sha": "c" * 40},
        {"payload_sha256": "d" * 64},
        {"kind": "ai_review"},
    ):
        copied = deepcopy(genuine)
        copied.update(changed)
        assert not store.verify(copied, **fields), changed


def test_receipt_from_another_owner_cannot_be_replayed(tmp_path):
    first = ProtectedReceipts(tmp_path / "first")
    second = ProtectedReceipts(tmp_path / "second")
    fields = {
        "kind": "ai_review",
        "work_order_id": "wo-1",
        "commit_sha": "a" * 40,
        "payload_sha256": "b" * 64,
    }
    assert not second.verify(first.issue(**fields), **fields)
