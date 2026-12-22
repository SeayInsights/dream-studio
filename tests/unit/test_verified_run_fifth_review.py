"""Regression tests for the defects the fifth independent review reproduced (work orders ee9f8328, 77a27fa9, cf5bd412,
e35ea1de).

Each test states the defect it closes. They are kept apart from the module tests so the review's findings can be read
as a set. C-numbers are the review's own.
"""

from __future__ import annotations

import ast
import json
import os
import random
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from core.verified_runs import owner as owner_module
from core.verified_runs import task_loop as task_loop_module
from core.verified_runs.check_runner import CheckError, run_check
from core.verified_runs.duplicates import Registry
from core.verified_runs.evidence import GENESIS, _entry_hash, read_record
from core.verified_runs.isolation import (
    PromotionRefused,
    PromotionRequest,
    capture,
    create_run_workspace,
    promote,
)
from core.verified_runs.owner import (
    OwnerActionRefused,
    approve_exception,
    promote_recorded,
    record_path,
)
from core.verified_runs.providers.base import PROVIDER_ENV, Usage, WorkspacePolicy
from core.verified_runs.pyfunctions import extract_functions
from core.verified_runs.review import build_view
from core.verified_runs.session import CheckSpec, TaskSpec, run_verified_task
from core.verified_runs.task_loop import TaskBudget
from tests.unit.test_verified_run_fourth_review import (
    ADD_CHECK,
    ADD_GOOD,
    CONTRACT,
    TEST_ADD,
    Scripted,
    _exclude,
    _link,
    _promotable,
    git,
    make_target,
    refusals,
    run,
    tip,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.delenv(PROVIDER_ENV, raising=False)


# ---- C1: a function under match / except* was invisible to the change analysis -----------------------------------------

ADD_BODY = "def add(a, b):\n    return a + b\n"


def _indented(text: str, depth: int) -> str:
    pad = "    " * depth
    return "".join(pad + line + "\n" for line in text.splitlines())


# Every compound statement Python has that holds statements, each with the def in every branch it has.
WRAPPERS = {
    "if": "if x:\n{d1}",
    "else": "if x:\n    pass\nelse:\n{d1}",
    "elif": "if x:\n    pass\nelif y:\n{d1}",
    "for": "for i in x:\n{d1}",
    "for-else": "for i in x:\n    pass\nelse:\n{d1}",
    "while": "while x:\n{d1}",
    "with": "with x:\n{d1}",
    "try": "try:\n{d1}\nexcept ValueError:\n    pass",
    "except": "try:\n    pass\nexcept ValueError:\n{d1}",
    "try-else": "try:\n    pass\nexcept ValueError:\n    pass\nelse:\n{d1}",
    "finally": "try:\n    pass\nfinally:\n{d1}",
    "try-star": "try:\n    pass\nexcept* ValueError:\n    pass\nelse:\n{d1}",
    "except-star": "try:\n    pass\nexcept* ValueError:\n{d1}",
    "match": "match x:\n    case 1:\n{d2}",
    "match-default": "match x:\n    case 1:\n        pass\n    case _:\n{d2}",
    "async-for": "async for i in x:\n{d1}",
    "async-with": "async with x:\n{d1}",
    "class-in-match": "match x:\n    case 1:\n        class K:\n{d3}",
    "match-in-if-in-try": "try:\n    if x:\n        match y:\n            case 1:\n{d4}\nexcept E:\n    pass",
}


def _wrapped(kind: str) -> str:
    template = WRAPPERS[kind]
    out = template
    for depth in range(1, 5):
        out = out.replace("{d%d}" % depth, _indented(ADD_BODY, depth).rstrip("\n"))
    return out + "\n"


@pytest.mark.parametrize("kind", sorted(WRAPPERS))
def test_a_function_inside_any_compound_statement_is_found_by_the_change_analysis(kind):
    """C1: only if/try/with/for/while were descended into, so a def under match or except* was never analysed."""
    found = extract_functions(_wrapped(kind), "app.py")
    expected = "K.add" if kind == "class-in-match" else "add"
    assert expected in found, (kind, sorted(found))


def test_every_statement_type_that_nests_statements_is_covered_by_a_wrapper():
    """C1, the guard: the next statement type Python adds that holds statements fails here until it is wrapped."""
    nesting = {
        cls.__name__
        for cls in vars(ast).values()
        if isinstance(cls, type)
        and issubclass(cls, ast.stmt)
        and any(
            name in cls._fields for name in ("body", "orelse", "finalbody", "handlers", "cases")
        )
    } - {"FunctionDef", "AsyncFunctionDef", "ClassDef"}
    seen = set()
    for kind in WRAPPERS:
        for node in ast.walk(ast.parse(_wrapped(kind))):
            seen.add(type(node).__name__)
    assert nesting <= seen, f"no wrapper exercises {sorted(nesting - seen)}"


def test_a_function_hidden_under_match_does_not_pass_the_contract_gates_without_a_contract(
    tmp_path,
):
    """C1, end to end: a one-line ``match`` made contracts, duplicates and effectiveness pass with no contract."""
    code = _wrapped("match")

    class NoContract(Scripted):
        def __init__(self):
            super().__init__(code)
            self.files = {"app.py": code, "test_app.py": TEST_ADD}

    target = make_target(tmp_path)
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1)),
        NoContract(),
        registry=Registry(tmp_path / "registry.db"),
        run_id="r1",
    )
    gates = {g.name: g.state for g in result.verdict.gates}
    assert gates["contracts"] != "pass", gates
    assert result.verdict.outcome not in ("PASS", "PASS_BY_EXCEPTION")


# ---- C2, C11 and the suspected forms: the glob policy -------------------------------------------------------------------


def _glob(policy: WorkspacePolicy, pattern: str):
    return policy.decide("Glob", {"pattern": pattern})


@pytest.fixture
def policy(tmp_path):
    return WorkspacePolicy(tmp_path, protected_names=(".git", ".claude"), windows=False)


@pytest.mark.parametrize(
    "pattern",
    [
        ".gi[!T]/config",
        ".[!A-Z]it/config",
        ".[!G]it/config",
        ".cl[!A]ude/settings.json",
        ".gi[^X]/config",
        ".gi[^T]/config",
        ".[^A-Z]it/**",
        ".[!A-F]it/*",
        "src/.gi[!T]/config",
    ],
)
def test_a_negated_class_that_matches_a_protected_name_is_denied_in_either_case(policy, pattern):
    """C2: the pattern was lowercased before matching, so ``.gi[!T]`` became ``.gi[!t]``, which misses ``.git``."""
    assert not _glob(policy, pattern).allow, pattern


@pytest.mark.parametrize("pattern", ["src/**/*.py", "docs/*.md", "[!.]*/x.py", "tests/test_*.py"])
def test_ordinary_globs_are_still_allowed(policy, pattern):
    assert _glob(policy, pattern).allow, pattern


def test_the_policy_never_allows_a_glob_that_a_real_glob_engine_resolves_into_protected_state(
    tmp_path,
):
    """C2, the guard: every glob the policy allows, run against Python's own matcher both case-sensitively and not,
    must not reach ``.git`` or ``.claude``. A bare ``*`` or ``**`` segment is the documented open case and is skipped.
    """
    root = tmp_path / "tree"
    for rel in (".git/config", ".git/HEAD", ".claude/settings.json", "src/a.py", "README.md"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x\n", encoding="utf-8")
    policy = WorkspacePolicy(root, protected_names=(".git", ".claude"), windows=False)
    pieces = [
        ".",
        "g",
        "i",
        "t",
        "G",
        "I",
        "T",
        "c",
        "l",
        "a",
        "u",
        "d",
        "e",
        "C",
        "L",
        "A",
        "U",
        "D",
        "E",
    ]
    pieces += ["s", "r", "*", "?", "[", "]", "!", "^", "-", "gi", ".git", ".claude", "[!T]", "[!t]"]
    pieces += ["[^T]", "[A-Z]", "[a-z]", "[!A-Z]", "[^a-z]", "[gG]", "[!G]", "[!a-f]", "**", "/"]
    rng = random.Random(5)
    allowed = 0
    for _ in range(4000):
        pattern = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 9)))
        segments = pattern.replace("\\", "/").split("/")
        if any(s and not s.strip("*") for s in segments):
            continue  # a segment of only * is the documented open case
        if not _glob(policy, pattern).allow:
            continue
        allowed += 1
        for case_sensitive in (True, False):
            try:
                hits = [
                    p.relative_to(root) for p in root.glob(pattern, case_sensitive=case_sensitive)
                ]
            except (ValueError, IndexError, AttributeError, NotImplementedError, OSError):
                continue  # not a pattern the engine accepts
            bad = [h for h in hits if {part.lower() for part in h.parts} & {".git", ".claude"}]
            assert not bad, (pattern, case_sensitive, bad)
    assert allowed > 100, "the fuzz allowed too few patterns to mean anything"


@pytest.mark.parametrize(
    "name", ["aux.py", "src/con.py", "nul", "src/nul.c", "com1.txt", "src/lpt9.md", "prn"]
)
def test_windows_device_names_are_ordinary_names_off_windows(tmp_path, name):
    """C11: ``aux.py`` could never be written on Linux or macOS; the denial is Windows file-system behaviour."""
    on_linux = WorkspacePolicy(tmp_path, windows=False)
    on_windows = WorkspacePolicy(tmp_path, windows=True)
    target = {"file_path": str(tmp_path / name)}
    assert on_linux.decide("Write", target).allow, name
    assert not on_windows.decide("Write", target).allow, name


@pytest.mark.parametrize("name", ["src/COM\u00b9", "LPT\u00b2.txt", "com\u00b3"])
def test_the_superscript_device_names_windows_reserves_are_denied_on_windows(tmp_path, name):
    assert (
        not WorkspacePolicy(tmp_path, windows=True)
        .decide("Write", {"file_path": str(tmp_path / name)})
        .allow
    )


@pytest.mark.parametrize("pattern", ["GIT~1/**", ".git::$INDEX_ALLOCATION/*", "src/CLAUDE~1/x"])
def test_a_glob_that_names_an_alias_of_run_state_is_denied_on_windows_and_a_plain_name_off_it(
    tmp_path, pattern
):
    """Suspected in the review: a short name or an NTFS stream names the same folder as ``.git``."""
    protected = (".git", ".claude")
    assert not _glob(
        WorkspacePolicy(tmp_path, protected_names=protected, windows=True), pattern
    ).allow
    assert _glob(WorkspacePolicy(tmp_path, protected_names=protected, windows=False), pattern).allow


@pytest.mark.parametrize("windows", [False, True])
def test_a_colon_in_a_path_part_is_refused_on_every_platform(tmp_path, windows):
    """CI on Linux and macOS: ``app.py:stream`` is an NTFS stream on Windows, and was refused everywhere before the
    device-name denial was made Windows-only; only the device names are platform behaviour."""
    policy = WorkspacePolicy(tmp_path, windows=windows)
    assert not policy.decide("Read", {"file_path": "app.py:stream"}).allow


def test_git_stays_protected_off_windows(tmp_path):
    ws = WorkspacePolicy(tmp_path, windows=False)
    assert not ws.decide("Read", {"file_path": str(tmp_path / ".git" / "config")}).allow
    assert not ws.decide("Read", {"file_path": str(tmp_path / ".GIT" / "config")}).allow


# ---- C3: promotion replaced an excluded link where the run adds a folder ------------------------------------------------


def _link_in_holder(tmp_path, dangling: bool):
    target, ws = _promotable(tmp_path)
    _exclude(target, "d")
    destination = tmp_path / ("nowhere" if dangling else "elsewhere")
    if not dangling:
        destination.mkdir()
        (destination / "keep.txt").write_text("MINE\n", encoding="utf-8")
    if dangling:
        try:
            os.symlink(destination, target / "d", target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("this machine cannot create a symbolic link")
    elif not _link(target / "d", destination):
        pytest.skip("this machine cannot create a directory link")
    (ws.path / "d").mkdir()
    (ws.path / "d" / "x.txt").write_text("PROVIDER\n", encoding="utf-8")
    return target, ws, destination


@pytest.mark.parametrize("dangling", [False, True], ids=["link-to-folder", "dangling-link"])
def test_an_excluded_link_where_the_run_adds_a_folder_is_refused_not_replaced(tmp_path, dangling):
    """C3: ``is_dir()`` is true through a link and ``exists()`` false for a dangling one, so neither was flagged."""
    target, ws, destination = _link_in_holder(tmp_path, dangling)
    cap = capture(ws)
    before = tip(target)
    with pytest.raises(PromotionRefused, match="overwrite"):
        promote(ws, cap, PromotionRequest("PASS", cap.tree_hash))
    assert tip(target) == before
    assert os.path.islink(target / "d") or os.path.isjunction(target / "d")
    if not dangling:
        assert (destination / "keep.txt").read_text(encoding="utf-8") == "MINE\n"


# ---- C4: a refusal after the checkout was touched must restore it, or say it could not ----------------------------------


# A smudge filter (run by git's own sh) that fails only on the run's version of a file, so the target's version can
# still be checked out again when the checkout is restored.
_FAILS_ON_THE_RUN = 'f=$(mktemp); cat > "$f"; if grep -q RUNVERSION "$f"; then rm -f "$f"; exit 1; fi; cat "$f"; rm -f "$f"'


def _filter_target(tmp_path, smudge: str):
    target, ws = _promotable(
        tmp_path,
        {
            "README.md": "x\n",
            "a.txt": "orig\n",
            "b.dat": "orig\n",
            ".gitattributes": "b.dat filter=bad\n",
        },
    )
    git(target, "config", "filter.bad.smudge", smudge)
    git(target, "config", "filter.bad.required", "true")
    git(target, "config", "filter.bad.clean", "cat")
    (ws.path / "a.txt").write_text("run version\n", encoding="utf-8")
    (ws.path / "b.dat").write_text("RUNVERSION\n", encoding="utf-8")
    return target, ws


def test_a_refusal_after_a_filter_failed_partway_leaves_the_target_checkout_as_it_was(tmp_path):
    """C4: the ref did not move but a.txt held the run's version and b.dat was gone; the docstring said untouched."""
    target, ws = _filter_target(tmp_path, _FAILS_ON_THE_RUN)
    cap = capture(ws)
    before = tip(target)
    with pytest.raises(PromotionRefused, match="could not take the result") as refused:
        promote(ws, cap, PromotionRequest("PASS", cap.tree_hash))
    assert tip(target) == before
    assert git(target, "status", "--porcelain") == ""
    assert (target / "a.txt").read_text(encoding="utf-8") == "orig\n"
    assert "left with changes" not in str(refused.value)


def test_a_refusal_that_could_not_restore_the_checkout_says_so(tmp_path):
    """C4: when even the restore cannot run, the refusal names the checkout and the command, not just the cause."""
    target, ws = _filter_target(tmp_path, "false")
    cap = capture(ws)
    before = tip(target)
    with pytest.raises(PromotionRefused) as refused:
        promote(ws, cap, PromotionRequest("PASS", cap.tree_hash))
    assert tip(target) == before
    dirty = git(target, "status", "--porcelain") != ""
    assert ("left with changes" in str(refused.value)) == dirty


# ---- C5: a check that cannot start ---------------------------------------------------------------------------------------


def test_a_command_that_cannot_start_is_a_check_that_did_not_run(tmp_path):
    ws = create_run_workspace(make_target(tmp_path), tmp_path / "runs", "r1")
    cap = capture(ws)
    with pytest.raises(CheckError, match="could not be started"):
        run_check(ws.path, ("definitely-not-a-command-xyz", "x"), "lint", cap.tree_hash)


def test_a_check_whose_command_does_not_exist_fails_the_checks_gate_and_the_run_still_ends_with_a_verdict(
    tmp_path,
):
    """C5: a mistyped ``--check`` raised out of the session after the paid run and left a record with no verdict."""
    target = make_target(tmp_path)
    home = tmp_path / "home"
    result = run_verified_task(
        target,
        home,
        TaskSpec(
            "write add",
            checks=[CheckSpec("lint", ("definitely-not-a-command-xyz", "x"))],
            budget=TaskBudget(max_attempts=1),
        ),
        Scripted(),
        run_id="r1",
    )
    gates = {g.name: g for g in result.verdict.gates}
    assert gates["checks"].state == "fail"
    assert result.verdict.outcome not in ("PASS", "PASS_BY_EXCEPTION")
    checks = read_record(record_path(home, "r1")).payloads("check")
    assert any("could not be started" in " ".join(c.get("notes", [])) for c in checks)
    assert any(
        n.get("review") == "verdict" for n in read_record(record_path(home, "r1")).payloads("note")
    )


# ---- C6: owner promote when git cannot answer ----------------------------------------------------------------------------


def _cli(args, tmp_path):
    env = dict(
        os.environ,
        HOME=str(tmp_path / "h"),
        USERPROFILE=str(tmp_path / "h"),
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
    )
    env.pop(PROVIDER_ENV, None)
    return subprocess.run(
        [sys.executable, "-m", "interfaces.cli.ds", "verified-run", *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )


def test_owner_promote_refuses_when_the_target_branch_is_gone(tmp_path):
    """C6: ``IsolationError`` from ``git rev-parse`` was not a ``PromotionRefused``, so it escaped as a traceback."""
    target, home, _ = run(tmp_path, registry=True)
    git(target, "branch", "-m", "main", "trunk")
    with pytest.raises(OwnerActionRefused, match="could not be checked"):
        promote_recorded(home, "r1", confirmed=True)
    assert [r["action"] for r in refusals(home)] == ["promote"]


def test_owner_promote_refuses_when_the_target_folder_is_gone(tmp_path):
    target, home, _ = run(tmp_path, registry=True)
    target.rename(tmp_path / "moved")
    with pytest.raises(OwnerActionRefused, match="could not be checked"):
        promote_recorded(home, "r1", confirmed=True)


def test_the_promote_command_prints_a_refusal_not_a_traceback(tmp_path):
    target, home, _ = run(tmp_path, registry=True)
    git(target, "branch", "-m", "main", "trunk")
    done = _cli(["promote", "r1", "--runs-home", str(home), "--yes"], tmp_path)
    assert done.returncode == 1 and "Traceback" not in done.stderr, done.stderr[-800:]
    assert "could not be checked" in done.stderr


# ---- C7: promotion refused after the run ----------------------------------------------------------------------------------


def test_a_promotion_refused_after_the_run_is_reported_with_the_run_not_raised(tmp_path):
    """C7: ``start --promote`` into a dirty target raised after the paid run, hiding the run id, head and review."""
    dirty = tmp_path / "target" / "README.md"

    def dirty_the_target():
        dirty.write_text("uncommitted\n", encoding="utf-8")

    target, home, result = run(
        tmp_path, registry=True, promote_on_pass=True, on_run=dirty_the_target
    )
    assert result.promoted_commit is None
    assert result.promotion_refused and "uncommitted" in result.promotion_refused
    assert result.verdict.outcome == "PASS" and result.head
    assert read_record(record_path(home, "r1")).status == "complete"
    # and the owner can promote the same run once the checkout is clean
    git(target, "checkout", "--", "README.md")
    assert promote_recorded(home, "r1", confirmed=True).commit == tip(target)


# ---- C8: a record that does not verify ------------------------------------------------------------------------------------


def _rewrite(home: Path, edit, *, rechain: bool = False) -> None:
    path = record_path(home, "r1")
    entries = [
        json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line.strip()
    ]
    for entry in entries:
        edit(entry)
    if rechain:
        prev = GENESIS
        for entry in entries:
            entry["prev"] = prev
            entry["hash"] = _entry_hash(entry["seq"], entry["kind"], entry["payload"], prev)
            prev = entry["hash"]
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")


def _kind_is_a_list(entry):
    if entry["seq"] == 2:
        entry["kind"] = []


def _capture_is_a_string(entry):
    if entry["kind"] == "capture":
        entry["payload"] = "x"


def _entry_is_a_list(entry):
    if entry["seq"] == 3:
        entry.clear()
        entry.update({"seq": "3", "kind": "x", "payload": 1, "prev": 5, "hash": None})


@pytest.mark.parametrize("edit", [_kind_is_a_list, _capture_is_a_string, _entry_is_a_list])
def test_a_record_with_a_changed_entry_is_shown_as_tampered_by_every_reader(tmp_path, edit):
    """C8: ``show``, ``list``, ``promote`` and ``approve`` died with a traceback instead of saying tampered."""
    target, home, _ = run(tmp_path, registry=True)
    _rewrite(home, edit)
    record = read_record(record_path(home, "r1"))
    assert record.status == "tampered"
    assert "TAMPERED" in build_view(record).render()
    for args in (["show", "r1"], ["list"], ["promote", "r1", "--yes"], ["approve", "r1"]):
        done = _cli([*args, "--runs-home", str(home)], tmp_path)
        assert "Traceback" not in done.stderr, (args, done.stderr[-600:])
    assert _cli(["list", "--runs-home", str(home)], tmp_path).returncode == 0


@pytest.mark.parametrize("edit", [_capture_is_a_string])
def test_a_record_rewritten_with_its_hashes_recomputed_into_a_wrong_shape_is_refused_not_a_crash(
    tmp_path, edit
):
    """C8: a re-chained forgery is not detectable unanchored; it must still be a refusal, not a traceback."""
    target, home, _ = run(tmp_path, registry=True)
    _rewrite(home, edit, rechain=True)
    with pytest.raises(OwnerActionRefused, match="not shaped like one Studio writes"):
        promote_recorded(home, "r1", confirmed=True)
    with pytest.raises(OwnerActionRefused, match="not shaped like one Studio writes"):
        approve_exception(home, "r1", "duplicates", confirmed=True)


# ---- C9: the approvals lock ------------------------------------------------------------------------------------------------


def test_many_approvals_at_once_never_raise_and_never_overlap(tmp_path):
    """C9: the stat after a failed create raced the holder's delete, and Windows refuses an open mid-delete."""
    errors, inside, worst = [], [0], [0]
    guard = threading.Lock()

    def worker():
        for _ in range(120):
            try:
                with owner_module._approvals_lock(tmp_path, "r1", wait_s=30):
                    with guard:
                        inside[0] += 1
                        worst[0] = max(worst[0], inside[0])
                    with guard:
                        inside[0] -= 1
            except BaseException as exc:  # the test reports every kind
                errors.append(repr(exc)[:100])

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors[:5]
    assert worst[0] == 1


@pytest.mark.parametrize("first_error", [FileExistsError, PermissionError])
def test_a_lock_that_vanishes_between_the_failed_create_and_the_stat_is_retried(
    tmp_path, monkeypatch, first_error
):
    """C9, deterministic: the create fails as if held, the lock is gone by the time it is looked at."""
    real_open, calls = os.open, []

    def flaky(path, flags, *args, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            raise first_error()
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", flaky)
    with owner_module._approvals_lock(tmp_path, "r1", wait_s=5):
        pass
    assert len(calls) == 2


# ---- C10: a missing contract is worth another attempt without a named check -----------------------------------------------


class Forgetful(Scripted):
    """The first attempt forgets the contract file; the second writes it."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    def run(self, spec, policy, on_event=None, stop_check=None):
        self.calls += 1
        self.files = {"app.py": ADD_GOOD, "test_app.py": TEST_ADD}
        if self.calls > 1:
            self.files["studio-contracts.json"] = CONTRACT
        return super().run(spec, policy, on_event, stop_check)


@pytest.mark.parametrize("named", [True, False], ids=["named-check", "no-named-check"])
def test_a_missing_contract_is_retried_whether_or_not_a_check_was_named(tmp_path, named):
    """C10: with no named check the run stopped after one attempt and left the owner a contracts gap to waive."""
    provider = Forgetful()
    result = run_verified_task(
        make_target(tmp_path),
        tmp_path / "home",
        TaskSpec(
            "write add",
            checks=[ADD_CHECK] if named else [],
            budget=TaskBudget(max_attempts=3),
        ),
        provider,
        run_id="r1",
    )
    gates = {g.name: g.state for g in result.verdict.gates}
    assert provider.calls == 2 and len(result.task.attempts) == 2
    assert gates["contracts"] == "pass"
    if not named:
        assert gates["named_check"] == "unverified"


def test_only_a_claim_that_follows_from_no_named_check_is_left_alone():
    class Stub:
        def __init__(self, gates):
            self.gates, self.waived = gates, ()

    def gate(name, state):
        from core.verified_runs.verdict import Gate

        return Gate(name, state, "x", True)

    no_check = gate("named_check", "unverified")
    assert task_loop_module._retriable(Stub([no_check, gate("contracts", "unverified")]))
    assert task_loop_module._retriable(Stub([no_check, gate("test_effectiveness", "unverified")]))
    assert not task_loop_module._retriable(Stub([no_check, gate("claims", "unverified")]))


# ---- nits ------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tokens, flagged", [(1000, False), (1001, True)], ids=["exactly-at-the-cap", "one-over"]
)
def test_a_pass_that_used_exactly_its_token_cap_is_not_over_budget(tmp_path, tokens, flagged):
    """Nit: ``>=`` is right for 'is there budget to start another attempt' and wrong for 'did it go over'."""
    _, _, result = run(
        tmp_path,
        registry=True,
        budget=TaskBudget(max_attempts=1, max_tokens=1000),
        usage=Usage(input_tokens=tokens - 400, output_tokens=400),
    )
    assert result.verdict.outcome == "PASS"
    assert bool(result.task.over_budget) is flagged


def test_every_refused_owner_action_on_a_recorded_run_is_logged(tmp_path):
    """Nit: only verdict, over-budget and promotion refusals were logged, though the guide says every refusal is."""
    target, home, result = run(tmp_path, registry=True)
    head = read_record(record_path(home, "r1")).chain.head
    workspace = result.workspace.path
    moved = workspace.with_name(workspace.name + "_away")

    with pytest.raises(OwnerActionRefused):
        promote_recorded(home, "r1", confirmed=False)
    with pytest.raises(OwnerActionRefused):
        approve_exception(home, "r1", "duplicates", confirmed=False)
    with pytest.raises(OwnerActionRefused):
        approve_exception(home, "r1", "no-such-gate", confirmed=True)
    os.rename(workspace, moved)
    with pytest.raises(OwnerActionRefused):
        promote_recorded(home, "r1", confirmed=True)
    os.rename(moved, workspace)
    promote_recorded(home, "r1", confirmed=True)
    with pytest.raises(OwnerActionRefused, match="already promoted"):
        promote_recorded(home, "r1", confirmed=True)

    logged = refusals(home)
    assert [e["action"] for e in logged] == ["promote", "approve", "approve", "promote", "promote"]
    assert all(e["result"] == "refused" and e["reason"] for e in logged)
    # the promotion itself is in the chain; the refusals are not
    kinds = [e["kind"] for e in read_record(record_path(home, "r1")).entries]
    assert kinds.count("promotion") == 1 and head in {
        e["prev"] for e in read_record(record_path(home, "r1")).entries
    }


def test_a_refusal_for_a_run_that_has_no_record_creates_nothing(tmp_path):
    home = tmp_path / "home"
    (home / "escape").mkdir(
        parents=True
    )  # what ``records/../escape`` reaches: a folder that must not get a log
    for run_id in ("nope", "../escape"):
        with pytest.raises(OwnerActionRefused):
            promote_recorded(home, run_id, confirmed=True)
    assert not (home / "records").exists()
    assert not (home / "escape" / "owner-actions.jsonl").exists()


@pytest.mark.parametrize("spent, over_at_cap", [(True, True), (False, False)])
def test_the_cap_itself_is_spent_but_not_exceeded_for_tokens_and_spend(spent, over_at_cap):
    """Nit, direct: a total equal to the cap leaves no budget for another attempt, and is not a task over its cap."""
    from core.verified_runs.spend import Totals

    budget = TaskBudget(max_tokens=1000, max_estimated_usd=2.0)
    at_cap = Totals(1, 1000, 1, 1.0, 1, None, 0)
    assert bool(task_loop_module._over(budget, at_cap, spent=spent)) is over_at_cap
    at_cap_usd = Totals(1, 10, 1, 2.0, 1, None, 0)
    assert bool(task_loop_module._over(budget, at_cap_usd, spent=spent)) is over_at_cap
    past = Totals(1, 1001, 1, 2.5, 1, None, 0)
    assert task_loop_module._over(budget, past, spent=spent)
