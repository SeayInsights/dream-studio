"""Adversarial checks for evidence that a wrapped provider cannot manufacture."""

from __future__ import annotations

from copy import deepcopy
import os
import subprocess
import sys

from core.verified_runs.check_runner import run_check
from core.verified_runs.receipts import ProtectedReceipts
from core.verified_runs.verdict import gate_check_isolation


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


def test_host_executed_check_cannot_support_admission():
    class Record:
        tree_hash = "a" * 40
        status = "complete"

        def __init__(self, isolation):
            self.isolation = isolation

        def payloads(self, kind):
            assert kind == "check"
            return [
                {
                    "check_id": "test",
                    "tree_hash": self.tree_hash,
                    "passed": True,
                    "isolation": self.isolation,
                }
            ]

    unsafe = gate_check_isolation(Record("none"))
    assert unsafe.state == "fail" and not unsafe.waivable
    assert gate_check_isolation(Record("docker-no-mount")).state == "pass"


def test_legacy_host_check_can_read_outside_run_and_is_labeled_unsafe(tmp_path, monkeypatch):
    # The commit below must not read this machine's git config: a signing agent configured there (1Password, GPG)
    # refuses to sign when it is locked, and the test then fails for a reason that has nothing to do with it.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    owner = tmp_path / "owner-secret"
    owner.write_text("sentinel", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True, encoding="utf-8"
        ).stdout.strip()

    git("init", "-q")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    git("add", "app.py")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
    tree = git("rev-parse", "HEAD^{tree}")
    code = f"from pathlib import Path; print(Path({str(owner)!r}).read_text())"
    result = run_check(repo, (sys.executable, "-c", code), "probe", tree)
    assert result["passed"] and "sentinel" in result["output_tail"]
    assert result["isolation"] == "none"
