"""`ds work-order store-artifact`: an authentication work order can store its api_contract
and security_scan through the CLI and pass the gates that read them (work order 798de0f1).

Before this, no command stored an enveloped api_contract or security_scan, and the gates
refuse every other way in (an envelope-less scan on a post-cutover work order, a contract
whose Status is not Ratified). The gates are driven here for real -- `run_gate_check` against
a real authority -- because a stored artifact that the gate then rejects would be the same
defect one step later.

The line the tests hold: a scan is MEASURED (a finding blocks, the caller supplies no
content), and a contract cannot ratify itself.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from core.config.sqlite_bootstrap import bootstrap_database
from core.work_orders import store_artifact
from core.work_orders.artifacts import get_wo_artifact, get_wo_artifact_envelope
from core.work_orders.close_gates import run_gate_check

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = "2026-12-01T00:00:00+00:00"  # after the provenance and ratification cutovers

CONTRACT = (
    "# Login API\n\nPOST /login accepts a username and password and returns a session token.\n"
    "Errors: 401 on bad credentials, 429 after five attempts a minute.\n"
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True, encoding="utf-8"
    ).stdout.strip()


@pytest.fixture
def world(tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")

    home = tmp_path / "home"
    db = home / "state" / "studio.db"
    db.parent.mkdir(parents=True)
    bootstrap_database(db)
    pid, mid, wid = (str(uuid.uuid4()) for _ in range(3))
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects (project_id, name, description, status, project_path,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        (pid, "P", "", "active", str(repo), NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_milestones (milestone_id, project_id, title, status, order_index,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        (mid, pid, "M", "active", 1, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title,"
        " description, work_order_type, status, sequence_order, created_at, updated_at,"
        " last_updated_at) VALUES (?,?,?,?,?,?,'pushed',1,?,?,?)",
        (wid, pid, mid, "Auth", "desc", "authentication", NOW, NOW, NOW),
    )
    conn.commit()
    conn.close()
    return {"repo": repo, "home": home, "db": db, "pid": pid, "wid": wid, "tmp": tmp_path}


def _gate(world, name):
    conn = sqlite3.connect(str(world["db"]))
    try:
        return run_gate_check(
            name,
            planning_root=world["tmp"] / "planning",
            work_order_id=world["wid"],
            project_id=world["pid"],
            conn=conn,
            db_path=world["db"],
        )
    finally:
        conn.close()


def _scan(world, **kw):
    return store_artifact.store_security_scan(
        world["wid"], db_path=world["db"], project_root=world["repo"], base_ref="HEAD", **kw
    )


# -- security_scan: measured -----------------------------------------------------------


def test_a_clean_scan_is_stored_with_provenance_and_passes_its_gate(world):
    (world["repo"] / "ok.py").write_text("print('hi')\n", encoding="utf-8")
    ok_before, _ = _gate(world, "security_scan")
    assert ok_before is False, "precondition: nothing stored yet"

    report = _scan(world)

    assert report["ok"] and report["verdict"] == "PASS" and report["files_checked"] == 1
    _, envelope = get_wo_artifact_envelope(world["wid"], "security_scan", db_path=world["db"])
    assert envelope["generator"] == store_artifact.SECURITY_GENERATOR
    assert envelope["head_commit_sha"] == _git(world["repo"], "rev-parse", "HEAD")
    assert report["head_commit_sha"] == envelope["head_commit_sha"], "report is read back"
    assert _gate(world, "security_scan") == (True, "")


def test_a_finding_is_stored_as_blocked_and_the_gate_refuses_it(world):
    (world["repo"] / "bad.py").write_text(
        "import subprocess\nsubprocess.run(cmd, shell=True)\n", encoding="utf-8"
    )

    report = _scan(world)

    assert report["ok"] and report["verdict"] == "FAIL" and report["findings"] >= 1
    text = get_wo_artifact(world["wid"], "security_scan", db_path=world["db"])
    assert "BLOCKED: bad.py:2" in text
    ok, reason = _gate(world, "security_scan")
    assert ok is False and "BLOCKED" in reason


def test_a_scan_of_something_that_cannot_be_scanned_is_refused_not_passed(world, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    for root in (plain, None):
        report = store_artifact.store_security_scan(
            world["wid"], db_path=world["db"], project_root=root
        )
        assert report["ok"] is False
    assert (
        get_wo_artifact(world["wid"], "security_scan", db_path=world["db"]) is None
    ), "a scan that could not look must not leave a clean-looking artifact"


# -- api_contract: a decision ----------------------------------------------------------


def test_a_draft_contract_is_stored_but_does_not_satisfy_the_gate(world):
    report = store_artifact.store_api_contract(
        world["wid"],
        content="Status: Draft\n\n" + CONTRACT,
        db_path=world["db"],
        project_root=world["repo"],
    )
    assert report["ok"] and report["status"] == "draft"
    ok, reason = _gate(world, "api_contract_and_security_review")
    assert ok is False and "not Ratified" in reason


def test_a_contract_cannot_ratify_itself(world):
    report = store_artifact.store_api_contract(
        world["wid"],
        content="Status: Ratified\n\n" + CONTRACT,
        db_path=world["db"],
        project_root=world["repo"],
    )
    assert report["ok"] is False and "cannot ratify itself" in report["error"]
    assert get_wo_artifact(world["wid"], "api_contract", db_path=world["db"]) is None


def test_ratifying_records_who_and_satisfies_both_close_gates(world):
    (world["repo"] / "ok.py").write_text("print('hi')\n", encoding="utf-8")
    report = store_artifact.store_api_contract(
        world["wid"],
        content="Status: Draft\n\n" + CONTRACT,
        db_path=world["db"],
        project_root=world["repo"],
        ratify=True,
        ratified_by="the owner",
    )
    assert report["ok"] and report["status"] == "ratified"
    assert report["generator"] == store_artifact.RATIFIED_GENERATOR
    stored = get_wo_artifact(world["wid"], "api_contract", db_path=world["db"])
    assert "Ratified-By: the owner at " in stored
    assert _scan(world)["ok"]

    assert _gate(world, "api_contract_and_security_review") == (True, "")
    assert _gate(world, "security_scan") == (True, "")


def test_ratification_without_a_name_and_a_stub_contract_are_refused(world):
    kw = {"db_path": world["db"], "project_root": world["repo"]}
    assert not store_artifact.store_api_contract(
        world["wid"], content=CONTRACT, ratify=True, ratified_by=" ", **kw
    )["ok"]
    assert not store_artifact.store_api_contract(world["wid"], content="TBD", **kw)["ok"]


# -- the CLI door ----------------------------------------------------------------------


def _cli(world, *args, stdin=subprocess.DEVNULL):
    proc = subprocess.run(
        [sys.executable, "-m", "interfaces.cli.ds", "work-order", "store-artifact", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        stdin=stdin,
        env={
            **__import__("os").environ,
            "DREAM_STUDIO_HOME": str(world["home"]),
            "DREAM_STUDIO_DB_PATH": str(world["db"]),
        },
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def test_the_cli_refuses_to_ratify_without_a_terminal_and_stores_nothing(world):
    contract = world["tmp"] / "contract.md"
    contract.write_text(CONTRACT, encoding="utf-8")
    code, out = _cli(world, world["wid"], "api_contract", "--from-file", str(contract), "--ratify")
    assert code == 1 and "needs the owner at a terminal" in out, out
    assert get_wo_artifact(world["wid"], "api_contract", db_path=world["db"]) is None


def test_the_cli_stores_a_draft_contract_and_prints_what_it_stored(world):
    contract = world["tmp"] / "contract.md"
    contract.write_text("Status: Draft\n\n" + CONTRACT, encoding="utf-8")
    code, out = _cli(world, world["wid"], "api_contract", "--from-file", str(contract))
    assert code == 0, out
    printed = json.loads(out)
    assert printed["kind"] == "api_contract" and printed["status"] == "draft"
    assert printed["generator"] == store_artifact.CONTRACT_GENERATOR


def test_the_cli_does_not_accept_supplied_content_for_a_scan(world):
    fake = world["tmp"] / "scan.md"
    fake.write_text("# Security scan\nVerdict: PASS\n", encoding="utf-8")
    code, out = _cli(world, world["wid"], "security_scan", "--from-file", str(fake))
    assert code == 1 and "measured, not supplied" in out, out
    assert get_wo_artifact(world["wid"], "security_scan", db_path=world["db"]) is None


def test_the_ratification_prompt_is_the_only_way_to_a_ratified_contract(world, monkeypatch):
    """Drive the real handler with the terminal answered: ratified only on RATIFY."""
    from interfaces.cli.commands import work_order_query as q

    contract = world["tmp"] / "contract.md"
    contract.write_text(CONTRACT, encoding="utf-8")
    common = {
        "work_order_id": world["wid"],
        "kind": "api_contract",
        "from_file": str(contract),
        "ratify": True,
        "ratified_by": "the owner",
        "base_ref": None,
        "source_root": REPO_ROOT,
        "dream_studio_home": world["home"],
    }
    monkeypatch.setattr(q, "_confirm_ratification", lambda _prompt: False)
    assert q._work_order_store_artifact(**common) == 1
    assert get_wo_artifact(world["wid"], "api_contract", db_path=world["db"]) is None

    monkeypatch.setattr(q, "_confirm_ratification", lambda _prompt: True)
    assert q._work_order_store_artifact(**common) == 0
    assert "Status: Ratified" in get_wo_artifact(world["wid"], "api_contract", db_path=world["db"])
