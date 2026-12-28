"""The run evidence record (work order 29998cbc): completeness, tree binding, tamper evidence, read-back, claim links.

Every test builds its own folder and git repository; nothing reads the operator's home.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from core.verified_runs.evidence import (
    GENESIS,
    REQUIRED_KINDS,
    EvidenceStore,
    EvidenceTampered,
    EvidenceTreeMismatch,
    EvidenceWriteError,
    catalog_payload,
    evaluate_claims,
    log_raw_lines,
    observe_capture,
    read_record,
    require_tree,
    verify_chain,
    verify_event_log,
)
from core.verified_runs.isolation import capture, create_run_workspace

TREE = "t" * 40


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def _entries(store: EvidenceStore, skip: tuple[str, ...] = ()) -> EvidenceStore:
    payloads = {
        "request": {"prompt": "fix add"},
        "criteria": ["add(1, 2) == 3"],
        "provider": {
            "name": "claude_code",
            "version": "2.1.331",
            "model": "m",
            "permission_mode": "default",
        },
        "event_log": {"file": "raw.jsonl", "lines": 3, "sha256": "x"},
        "capture": {
            "tree_hash": TREE,
            "changed_files": [{"path": "app.py", "sha256": "h-app"}],
        },
        "usage": {"input_tokens": 5},
        "catalog": catalog_payload(None),
    }
    for kind in REQUIRED_KINDS:
        if kind not in skip:
            store.append(kind, payloads[kind])
    return store


@pytest.fixture
def store(tmp_path: Path) -> EvidenceStore:
    return EvidenceStore(tmp_path / "run" / "evidence.jsonl")


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def _rewrite_consistently(path: Path, mutate) -> None:
    """What someone with write access can do: change entries and recompute every hash so the chain still verifies."""
    from core.verified_runs.evidence import _entry_hash

    entries = [json.loads(line) for line in _lines(path)]
    mutate(entries)
    prev = GENESIS
    out = []
    for number, entry in enumerate(entries, 1):
        entry["seq"], entry["prev"] = number, prev
        entry["hash"] = _entry_hash(number, entry["kind"], entry["payload"], prev)
        prev = entry["hash"]
        out.append(json.dumps(entry, sort_keys=True, separators=(",", ":")))
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def test_record_with_every_required_entry_is_complete(store):
    _entries(store)
    record = read_record(store.path)
    assert record.status == "complete" and record.missing == () and record.chain.ok
    assert record.tree_hash == TREE


@pytest.mark.parametrize("kind", REQUIRED_KINDS)
def test_a_run_missing_a_required_entry_is_incomplete_and_names_it(store, kind):
    _entries(store, skip=(kind,))
    record = read_record(store.path)
    assert record.status == "incomplete"
    assert record.missing == (kind,)


def test_an_empty_record_is_incomplete_and_names_everything_missing(store):
    record = read_record(store.path)
    assert record.status == "incomplete" and record.missing == REQUIRED_KINDS


def test_an_unknown_kind_and_unrecordable_data_are_refused(store):
    with pytest.raises(ValueError, match="unknown evidence kind"):
        store.append("verdict-ish", {})
    with pytest.raises(TypeError, match="not recordable"):
        store.append("note", {"where": Path("/somewhere")})
    assert not store.path.exists()


def test_tree_binding_refuses_evidence_for_a_different_tree(store):
    _entries(store)
    record = read_record(store.path)
    require_tree(record, TREE)
    with pytest.raises(EvidenceTreeMismatch, match="not evidence for that tree"):
        require_tree(record, "other" + "0" * 35)


def test_tree_binding_refuses_a_record_with_no_capture(store):
    _entries(store, skip=("capture",))
    with pytest.raises(EvidenceTreeMismatch, match="bound to no tree"):
        require_tree(read_record(store.path), TREE)


def test_changing_an_entry_is_detected_when_the_record_is_read(store):
    _entries(store)
    lines = _lines(store.path)
    entry = json.loads(lines[1])
    entry["payload"] = ["add(1, 2) == 4"]
    lines[1] = json.dumps(entry, sort_keys=True, separators=(",", ":"))
    store.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    record = read_record(store.path)
    assert record.status == "tampered" and not record.chain.ok
    assert any("entry 2 (criteria) was changed" in p for p in record.chain.problems)
    with pytest.raises(EvidenceTampered):
        require_tree(record, TREE)


def test_removing_an_entry_from_the_middle_is_detected(store):
    _entries(store)
    lines = _lines(store.path)
    del lines[2]
    store.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    record = read_record(store.path)
    assert record.status == "tampered"
    assert any("missing or out of order" in p for p in record.chain.problems)


def test_swapping_two_entries_is_detected(store):
    _entries(store)
    lines = _lines(store.path)
    lines[1], lines[2] = lines[2], lines[1]
    store.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert read_record(store.path).status == "tampered"


def test_a_garbled_or_blank_line_is_detected_not_skipped(store):
    _entries(store)
    with open(store.path, "ab") as handle:
        handle.write(b"not json\n\n")
    report, _ = verify_chain(store.path)
    assert not report.ok and any("not a readable entry" in p for p in report.problems)
    assert any("blank" in p for p in report.problems)


def test_an_unanchored_record_rewritten_consistently_is_not_detected_and_says_it_cannot_tell(store):
    _entries(store)
    anchor = store.head()
    _rewrite_consistently(store.path, lambda es: es[1].__setitem__("payload", ["add(1, 2) == 4"]))
    record = read_record(store.path)
    assert record.status == "complete" and record.chain.ok  # the limit, shown rather than hidden
    assert "cannot show that the whole record was not rewritten" in record.chain.statement()
    assert "the whole record rewritten with every hash recomputed" in record.chain.cannot_detect
    # With the head held outside the record, the same rewrite is caught.
    anchored = read_record(store.path, expected_head=anchor)
    assert anchored.status == "tampered"
    assert any("does not match the anchor" in p for p in anchored.chain.problems)


def test_entries_cut_off_the_end_need_the_anchor_to_be_noticed(store):
    _entries(store)
    anchor = store.head()
    lines = _lines(store.path)
    store.path.write_text("\n".join(lines[:-2]) + "\n", encoding="utf-8")
    assert read_record(store.path).chain.ok is True
    assert read_record(store.path, expected_head=anchor).status == "tampered"


def test_an_anchored_untouched_record_says_so(store):
    _entries(store)
    record = read_record(store.path, expected_head=store.head())
    assert record.status == "complete" and record.chain.anchored
    assert "matches the anchor held outside it" in record.chain.statement()


def test_the_record_does_not_call_itself_immutable():
    import core.verified_runs.evidence as evidence

    text = (evidence.__doc__ or "").lower()
    assert "tamper-evident, not immutable" in text
    report = verify_chain(Path("does-not-exist.jsonl"))[0]
    assert "immutable" not in report.statement().lower()


def test_appending_to_a_record_that_does_not_verify_is_refused(store):
    _entries(store)
    lines = _lines(store.path)
    store.path.write_text("\n".join(lines[:1] + lines[2:]) + "\n", encoding="utf-8")
    before = store.path.read_bytes()
    with pytest.raises(EvidenceTampered, match="refusing to extend"):
        store.append("note", {"text": "later"})
    assert store.path.read_bytes() == before


def test_a_second_append_waits_while_the_record_lock_is_held(store):
    import threading

    from core.verified_runs.evidence import _append_lock

    started = threading.Event()
    finished = threading.Event()

    def writer() -> None:
        started.set()
        store.append("note", {"text": "second"})
        finished.set()

    with _append_lock(store.path):
        thread = threading.Thread(target=writer)
        thread.start()
        assert started.wait(2)
        assert finished.wait(0.3) is False
    thread.join(5)
    assert finished.is_set()
    assert verify_chain(store.path)[0].ok


def test_a_lock_held_for_longer_than_a_minute_is_still_exclusive(store):
    """WO 37b1dbf7: the lock must not be reclaimable by age; only its holder dying frees it."""
    from core.verified_runs.evidence import _append_lock

    with _append_lock(store.path):
        lock = store.path.with_name(store.path.name + ".lock")
        aged = lock.stat().st_mtime - 61
        os.utime(lock, (aged, aged))
        with pytest.raises(EvidenceWriteError, match="held by another process"):
            with _append_lock(store.path, wait_s=0.1):
                pytest.fail("concurrent evidence append admitted")
        assert lock.exists()  # a refused writer must not have deleted the live owner's lock


_HOLDER = (
    "import sys, time\n"
    "from pathlib import Path\n"
    "from core.verified_runs.evidence import _append_lock\n"
    "with _append_lock(Path(sys.argv[1])):\n"
    "    print('held', flush=True)\n"
    "    sys.stdin.readline()\n"
)


def _repo_root() -> str:
    return str(Path(__file__).resolve().parents[2])


def test_a_lock_held_by_an_independent_process_excludes_us_and_dies_with_it(store):
    """Abandoned-owner recovery: killing the holder frees the lock; nobody deletes it."""
    import sys

    from core.verified_runs.evidence import _append_lock

    env = {**os.environ, "PYTHONPATH": _repo_root()}
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(store.path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=_repo_root(),
    )
    lock = store.path.with_name(store.path.name + ".lock")
    try:
        assert holder.stdout.readline().strip() == "held"
        aged = lock.stat().st_mtime - 3600
        os.utime(lock, (aged, aged))
        with pytest.raises(EvidenceWriteError, match="held by another process"):
            with _append_lock(store.path, wait_s=0.2):
                pytest.fail("concurrent evidence append admitted")
        holder.kill()  # the owner dies without releasing anything
        holder.wait(10)
        store.append("note", {"text": "recovered"})
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(10)
        for stream in (holder.stdin, holder.stdout):
            if stream:
                stream.close()
    assert lock.exists() and verify_chain(store.path)[0].ok


def test_a_write_that_reports_success_and_writes_nothing_is_a_failure_that_says_so(tmp_path):
    class Lossy(EvidenceStore):
        def _write(self, data: bytes) -> None:
            return None  # reports success, stores nothing

    lossy = Lossy(tmp_path / "evidence.jsonl")
    with pytest.raises(
        EvidenceWriteError, match="reported success but reading the store back does not show it"
    ):
        lossy.append("request", {"prompt": "x"})


def test_a_write_that_stores_something_else_is_a_failure(tmp_path):
    class Wrong(EvidenceStore):
        def _write(self, data: bytes) -> None:
            super()._write(data.replace(b"fix", b"fax"))

    with pytest.raises(EvidenceWriteError):
        Wrong(tmp_path / "evidence.jsonl").append("request", {"prompt": "fix it"})


def test_a_good_write_is_read_back_and_chained(store):
    first = store.append("request", {"prompt": "a"})
    second = store.append("criteria", ["b"])
    assert first["prev"] == GENESIS and second["prev"] == first["hash"]
    assert store.head() == second["hash"] and verify_chain(store.path)[0].ok


def test_the_catalog_entry_states_when_no_versions_were_available_and_records_them_when_present():
    absent = catalog_payload(None)
    assert (
        absent["available"] is False
        and "no agent or skill versions were available" in absent["note"]
    )
    present = catalog_payload({"review-claim-integrity": "1.2.0", "ds-core": "3.0.1"})
    assert present["available"] is True and present["versions"]["ds-core"] == "3.0.1"
    assert catalog_payload({})["available"] is False


def test_the_raw_event_log_is_hashed_into_the_record_and_a_change_to_it_is_noticed(store):
    log_raw_lines(store, ['{"type":"system"}', '{"type":"result"}'])
    record = read_record(store.path)
    assert verify_event_log(record) is None
    (store.path.with_name("raw-events.jsonl")).write_text("{}\n", encoding="utf-8")
    assert "is not the one the record hashed" in verify_event_log(record)
    store.path.with_name("raw-events.jsonl").unlink()
    assert "is missing" in verify_event_log(record)


def _repo_with_change(tmp_path: Path):
    target = tmp_path / "target"
    target.mkdir()

    def run(*a: str) -> None:
        subprocess.run(
            ["git", *a],
            cwd=target,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    run("init", "-q", "-b", "main")
    (target / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (target / "old.py").write_text("x = 1\n", encoding="utf-8")
    run("add", "-A")
    run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    ws = create_run_workspace(target, tmp_path / "runs", "r1", target_branch="main")
    (ws.path / "app.py").write_bytes(b"def add(a, b):\n    return a + b\n")
    (ws.path / "old.py").unlink()
    (ws.path / "new.py").write_bytes(b"y = 2\n")
    return ws, capture(ws)


def test_the_capture_entry_holds_the_content_hash_of_each_file_in_the_resulting_tree(tmp_path):
    ws, cap = _repo_with_change(tmp_path)
    payload = observe_capture(ws, cap)
    by_path = {f["path"]: f["sha256"] for f in payload["changed_files"]}
    assert by_path["app.py"] == hashlib.sha256(b"def add(a, b):\n    return a + b\n").hexdigest()
    assert by_path["new.py"] == hashlib.sha256(b"y = 2\n").hexdigest()
    assert by_path["old.py"] is None  # deleted by the run
    assert payload["tree_hash"] == cap.tree_hash and payload["base_commit"] == ws.base_commit


def _claim_record(store: EvidenceStore, claim: dict, checks: list[dict]) -> None:
    store.append(
        "capture",
        {
            "tree_hash": TREE,
            "changed_files": [
                {"path": "app.py", "sha256": "h-app"},
                {"path": "gone.py", "sha256": None},
            ],
        },
    )
    for check in checks:
        store.append("check", check)
    store.append("claim", claim)


GOOD_CHECK = {
    "check_id": "c1",
    "argv": ["pytest"],
    "exit_code": 0,
    "passed": True,
    "tree_hash": TREE,
}


def test_a_claim_linked_to_an_observed_file_and_a_passing_check_is_verified(store):
    claim = {
        "claim_id": "k1",
        "text": "add now adds",
        "files": [{"path": "app.py", "sha256": "h-app"}],
        "checks": ["c1"],
    }
    _claim_record(store, claim, [GOOD_CHECK])
    (result,) = evaluate_claims(read_record(store.path))
    assert result.status == "verified"


def test_a_claim_with_no_link_is_unverified(store):
    _claim_record(store, {"claim_id": "k1", "text": "it works"}, [GOOD_CHECK])
    (result,) = evaluate_claims(read_record(store.path))
    assert result.status == "unverified"
    assert (
        "no observed file is linked" in result.reasons
        and "no verification result is linked" in result.reasons
    )


@pytest.mark.parametrize(
    "claim, reason",
    [
        (
            {"files": [{"path": "app.py", "sha256": "h-app"}], "checks": []},
            "no verification result is linked",
        ),
        ({"files": [], "checks": ["c1"]}, "no observed file is linked"),
        (
            {"files": [{"path": "other.py", "sha256": "h"}], "checks": ["c1"]},
            "is not among the files observed",
        ),
        ({"files": [{"path": "app.py", "sha256": "h-app"}], "checks": ["nope"]}, "is not recorded"),
    ],
)
def test_a_claim_missing_either_kind_of_link_is_unverified(store, claim, reason):
    _claim_record(store, {"claim_id": "k", "text": "t", **claim}, [GOOD_CHECK])
    (result,) = evaluate_claims(read_record(store.path))
    assert result.status == "unverified"
    assert any(reason in r for r in result.reasons)


def test_a_check_run_against_another_tree_does_not_support_a_claim(store):
    other = {**GOOD_CHECK, "tree_hash": "z" * 40}
    claim = {
        "claim_id": "k",
        "text": "t",
        "files": [{"path": "app.py", "sha256": "h-app"}],
        "checks": ["c1"],
    }
    _claim_record(store, claim, [other])
    (result,) = evaluate_claims(read_record(store.path))
    assert result.status == "unverified" and any("different tree" in r for r in result.reasons)


def test_a_claim_citing_content_that_is_not_in_the_tree_is_contradicted(store):
    claim = {
        "claim_id": "k",
        "text": "t",
        "files": [{"path": "app.py", "sha256": "stale"}],
        "checks": ["c1"],
    }
    _claim_record(store, claim, [GOOD_CHECK])
    (result,) = evaluate_claims(read_record(store.path))
    assert result.status == "contradicted"


def test_a_claim_linked_to_a_failing_check_is_contradicted(store):
    failing = {**GOOD_CHECK, "exit_code": 1, "passed": False}
    claim = {
        "claim_id": "k",
        "text": "t",
        "files": [{"path": "app.py", "sha256": "h-app"}],
        "checks": ["c1"],
    }
    _claim_record(store, claim, [failing])
    (result,) = evaluate_claims(read_record(store.path))
    assert result.status == "contradicted" and any("did not pass" in r for r in result.reasons)


def test_a_claim_about_a_deleted_file_is_linked_by_its_absence(store):
    claim = {
        "claim_id": "k",
        "text": "gone.py removed",
        "files": [{"path": "gone.py", "sha256": None}],
        "checks": ["c1"],
    }
    _claim_record(store, claim, [GOOD_CHECK])
    (result,) = evaluate_claims(read_record(store.path))
    assert result.status == "verified"


def test_claims_in_a_record_with_no_capture_are_unverified(store):
    store.append(
        "claim",
        {
            "claim_id": "k",
            "text": "t",
            "files": [{"path": "app.py", "sha256": "h"}],
            "checks": ["c1"],
        },
    )
    (result,) = evaluate_claims(read_record(store.path))
    assert result.status == "unverified"


def test_an_entry_spliced_in_from_another_runs_record_is_detected(tmp_path):
    """Self-consistent and in the right position, so only the link to the entry before it can catch it."""
    mine = _entries(EvidenceStore(tmp_path / "a" / "evidence.jsonl"))
    other = EvidenceStore(tmp_path / "b" / "evidence.jsonl")
    other.append("request", {"prompt": "someone else's run"})
    other.append("criteria", ["something else"])
    lines = _lines(mine.path)
    lines[1] = _lines(other.path)[1]
    mine.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    report, _ = verify_chain(mine.path)
    assert not report.ok
    assert any("does not follow the entry before it" in p for p in report.problems)
    assert not any("was changed after it was written" in p for p in report.problems)


def test_an_earlier_attempts_raw_event_log_is_checked_too(store):
    log_raw_lines(store, ['{"type":"result","n":1}'], name="raw-events-1.jsonl")
    log_raw_lines(store, ['{"type":"result","n":2}'], name="raw-events-2.jsonl")
    record = read_record(store.path)
    assert verify_event_log(record) is None
    store.path.with_name("raw-events-1.jsonl").write_text("{}\n", encoding="utf-8")
    assert "raw-events-1.jsonl is not the one the record hashed" in verify_event_log(record)


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085", "\x0b", "\x0c", "\x1c"])
def test_a_payload_holding_a_unicode_line_separator_still_verifies(store, separator):
    store.append("note", {"output": f"before{separator}after"})
    store.append("note", {"output": "next"})
    report = read_record(store.path).chain
    assert report.ok and report.entries == 2


def test_a_record_with_a_blank_line_or_a_changed_entry_still_does_not_verify(store):
    store.append("note", {"a": 1})
    store.append("note", {"a": 2})
    text = store.path.read_text(encoding="utf-8")
    store.path.write_text(text + "\n", encoding="utf-8")
    assert not read_record(store.path).chain.ok
    store.path.write_text(text.replace('"a":2', '"a":3'), encoding="utf-8")
    assert not read_record(store.path).chain.ok
