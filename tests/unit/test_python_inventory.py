"""The Python inventory and the removal plan are generated from the checkout, and say so.

Operator direction 2026-12-29: all remaining Python is removed. ``core/gates/python_inventory.py``
classifies every Python-bearing tracked file, ``canonical/python-removal/inventory.json`` is what it
produces, and ``docs/architecture/python-removal-plan.md`` quotes it. These tests hold the three
together: a Python file that no rule places fails, a committed inventory that differs from a fresh
run fails, and a figure typed by hand in the plan fails. Each guard is also run against a mutated
input, so a guard that cannot fail is caught here.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from core.gates import python_inventory as pi

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def inventory() -> dict:
    return pi.full(REPO)


@pytest.fixture(scope="module")
def committed() -> dict:
    return json.loads((REPO / pi.INVENTORY).read_text(encoding="utf-8"))


def _git_ls(pattern: str) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z", pattern], cwd=REPO, capture_output=True, check=True
    ).stdout
    return sorted(p for p in out.decode("utf-8").split("\0") if p)


def test_every_tracked_python_file_is_classified(inventory, committed):
    """Every ``git ls-files '*.py'`` path has a class from a stated rule, in the code and in the
    committed file; the generator refuses a file no rule places."""
    tracked = _git_ls("*.py")
    assert len(tracked) > 500, "the walk reached a stub, not the repository"
    by_path = {r["path"]: r for r in committed["rows"]}
    missing = [p for p in tracked if p not in by_path]
    assert not missing, f"tracked Python files absent from {pi.INVENTORY}: {missing[:5]}"
    for p in tracked:
        row = by_path[p]
        assert row["kind"] == "python"
        assert row["class"] in ("shipped", "tooling", "test"), (p, row["class"])
        assert row["rule"] and row["owner"] and row["surface"] != "unclassified", p
    assert not [r for r in inventory["rows"] if r["class"] == "unclassified"]
    assert pi.problems_in(inventory, REPO) == []
    # Nothing in the committed file is a file git no longer tracks.
    everything = set(_git_ls("*"))
    assert [r["path"] for r in committed["rows"] if r["path"] not in everything] == []


def test_a_python_file_no_rule_places_fails_the_check(inventory):
    """Mutation: a new Python file under a directory no rule knows is unclassified, and the report
    names it. A file under a known package is classified and changes the committed inventory
    instead, so growth is a reviewed diff either way."""
    tracked = _git_ls("*")
    overlay = {"newtop/helper.py": "x = 1\n"}
    bad = pi.full(REPO, [*tracked, "newtop/helper.py"], overlay)
    found = pi.problems_in(bad, REPO)
    assert any(line.startswith("newtop/helper.py: no rule classifies") for line in found), found

    grown = pi.full(
        REPO,
        [*tracked, "core/work_orders/brand_new_module.py"],
        {"core/work_orders/brand_new_module.py": "x = 1\n"},
    )
    assert pi.problems_in(grown, REPO) == []
    assert pi.dumps(grown) != pi.dumps(inventory), "a new Python file must change the inventory"

    gone = pi.full(REPO, [p for p in tracked if p != "core/gates/pre_push.py"])
    assert pi.dumps(gone) != pi.dumps(inventory), "a removed Python file must change the inventory"


def test_the_committed_inventory_equals_a_fresh_run(inventory):
    committed_text = (REPO / pi.INVENTORY).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert committed_text == pi.dumps(
        inventory
    ), "inventory.json is stale: run `py -m core.gates.python_inventory --write`, review the diff"
    assert pi.dumps(pi.full(REPO)) == pi.dumps(inventory), "the generator is not deterministic"


def test_a_stale_inventory_is_reported(tmp_path):
    repo = tmp_path / "repo"
    (repo / "canonical" / "python-removal").mkdir(parents=True)
    (repo / "canonical" / "python-removal" / "inventory.json").write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "tool.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    assert pi.tracked_files(repo) == ["canonical/python-removal/inventory.json", "tool.py"]
    found = pi.problems(repo)
    assert any("tool.py: no rule classifies" in f for f in found)
    assert any("inventory.json is stale" in f for f in found)


def test_every_shipped_surface_names_its_replacement_or_none_yet(inventory, committed):
    workspace = {p.name for p in (REPO / "rust").iterdir() if (p / "Cargo.toml").is_file()}
    surfaces = {s["surface"]: s for s in committed["surfaces"]}
    shipped = {r["surface"] for r in committed["rows"] if r["class"] == "shipped"}
    assert shipped, "no shipped rows"
    for sid in shipped:
        assert sid in surfaces, f"shipped surface {sid} is not in the committed table"
        s = surfaces[sid]
        names = [c.strip() for c in s["replacement"].split(",")]
        assert names == ["none yet"] or set(names) <= workspace, (sid, s["replacement"])
        assert s["replacement"] == "none yet" or s["crates"], sid
    # The surfaces the work order names are all there.
    for sid in (
        "ds-router",
        "ds-commands",
        "installer",
        "mcp-server",
        "spool-daemon",
        "hook-emitters",
        "skill-templates",
        "gates",
    ):
        assert sid in surfaces and surfaces[sid]["replacement"], sid
    assert surfaces["mcp-server"]["replacement"] == "none yet"
    # Generated from the code: a crate is named only when rust/README.md names a file of the surface.
    live = {s["surface"]: s for s in pi.surface_table(inventory)}
    assert {k: v["replacement"] for k, v in live.items()} == {
        k: v["replacement"] for k, v in surfaces.items()
    }
    # And the gates of the manifest are the gates of the inventory.
    manifest = yaml.safe_load((REPO / "canonical/policies/pre-push.yaml").read_text("utf-8"))
    assert [g["id"] for g in committed["gates"]] == [g["id"] for g in manifest["gates"]]


def test_a_surface_naming_a_crate_that_does_not_exist_fails(inventory):
    bad = json.loads(json.dumps(inventory))
    for r in bad["rows"]:
        if r["surface"] == "mcp-server" and r["class"] == "shipped":
            r["rust"] = ["ds-not-a-crate"]
    assert any("not in the workspace" in f for f in pi.problems_in(bad, REPO))


def test_every_test_file_has_a_disposition(inventory, committed):
    tracked = [p for p in _git_ls("tests/*.py")]
    by_path = {r["path"]: r for r in committed["rows"]}
    assert len(tracked) > 400
    counts = {"port": 0, "freeze": 0, "retire": 0}
    for p in tracked:
        row = by_path[p]
        assert row["class"] == "test"
        assert row["disposition"] in counts, (p, row.get("disposition"))
        assert re.match(r"D[1-6] ", row["disposition_rule"]), p
        counts[row["disposition"]] += 1
    assert sum(counts.values()) == len(tracked)
    assert all(counts.values()), "a disposition no test has means a rule never fires"
    assert pi.problems_in(inventory, REPO) == []


def test_the_disposition_rules_decide_in_the_stated_order(inventory):
    rows = {r["path"]: r for r in inventory["rows"]}
    # D1: a test that drives the Rust port is frozen, whatever it is about.
    router = rows["tests/install_checks/test_ds_rust_routing.py"]
    assert (router["disposition"], router["disposition_rule"][:2]) == ("freeze", "D1")
    # D2: a support file retires with the suite.
    assert rows["tests/conftest.py"]["disposition"] == "retire"
    assert rows["tests/conftest.py"]["disposition_rule"].startswith("D2")
    # D3: a test of tooling retires with the tool.
    tooling_tests = [
        r
        for r in rows.values()
        if r["kind"] == "python" and r.get("disposition_rule", "")[:2] == "D3"
    ]
    assert tooling_tests and all(rows[t["subject"]]["class"] == "tooling" for t in tooling_tests)
    # Each rule gives the disposition it states.
    expected = {
        "D1": "freeze",
        "D2": "retire",
        "D3": "retire",
        "D4": "freeze",
        "D5": "port",
        "D6": "port",
    }
    for r in rows.values():
        if r["kind"] == "python" and r["class"] == "test":
            assert r["disposition"] == expected[r["disposition_rule"][:2]], r["path"]
    # D4 and D5 split on whether a crate or a recorder names the subject.
    for r in rows.values():
        if r["kind"] != "python" or r.get("disposition_rule", "")[:2] not in ("D4", "D5"):
            continue
        subject = rows[r["subject"]]
        has_rust = bool(subject.get("rust") or subject.get("oracle"))
        assert has_rust == (r["disposition_rule"][:2] == "D4"), r["path"]
        assert subject["class"] != "tooling"


def test_a_new_test_file_gets_a_disposition_and_a_support_file_retires(inventory):
    tracked = _git_ls("*")
    paths = {
        "tests/unit/test_zz_new.py": "from core.work_orders import queries\n\n\ndef test_a():\n    pass\n",
        "tests/unit/zz_helper.py": "x = 1\n",
    }
    grown = pi.full(REPO, [*tracked, *paths], paths)
    rows = {r["path"]: r for r in grown["rows"]}
    assert rows["tests/unit/test_zz_new.py"]["subject"] == "core/work_orders/queries.py"
    assert rows["tests/unit/test_zz_new.py"]["disposition"] in ("port", "freeze")
    assert rows["tests/unit/zz_helper.py"]["disposition"] == "retire"


def test_python_bearing_detection_on_known_shapes():
    bearing = pi.python_bearing
    assert bearing("a/b.py", "") == "python"
    assert bearing("tools/run", "#!/usr/bin/env python3\nprint(1)\n") == "python"
    assert bearing("tools/run", "#!/bin/sh\necho hi\n") is None
    assert (
        bearing(".github/workflows/x.yml", "steps:\n  - run: python -m pytest\n")
        == "embedded-python"
    )
    assert bearing(".github/workflows/x.yml", "steps:\n  - run: cargo test\n") is None
    # A comment, a crate name and a prose description are not a command.
    assert bearing("a.yaml", "# run `python -m x` by hand\nname: tree-sitter-python\n") is None
    assert (
        bearing("Makefile", "all:\n\t$(PYTHON) -m black .\n\tpy -3.12 x.py\n") == "embedded-python"
    )
    assert bearing("run.ps1", "# python is used\nWrite-Host hi\n") is None
    assert bearing("x.cmd", "rem python here\n@echo off\n") is None
    assert bearing("x.cmd", "py -3 tool.py\n") == "embedded-python"
    assert bearing("requirements.txt", "") == "python-config"
    assert bearing("rust/a/src/x.rs", "// DS_PYTHON in a comment\nfn f() {}\n") is None
    assert (
        bearing("rust/a/src/x.rs", 'let p = std::env::var("DS_PYTHON");\n') == "rust-spawns-python"
    )
    assert bearing("rust/a/src/lang.rs", 'Lang::Python => "python",\n') is None
    assert bearing("rust/a/tests/golden/x.json", "python -m x") is None
    assert bearing("docs/x.md", "run python -m x\n") is None
    assert pi.embedded_targets(
        "python -m core.gates.x --flag\npy tools/y.py\npython -m pytest tests/unit/test_a.py\n"
    ) == ["core.gates.x", "tools/y.py"]


def test_reachability_separates_shipped_tooling_and_unreferenced(committed):
    rows = {r["path"]: r for r in committed["rows"]}
    assert rows["interfaces/cli/ds_route.py"]["reach"] == "entry"
    assert rows["spool/ingestor.py"]["reach"] == "entry"
    assert rows["core/gates/pre_push.py"]["class"] == "tooling"
    assert rows["core/gates/rule_enforcement.py"]["class"] == "tooling"
    # A gate library that shipped code imports is shipped, not tooling.
    assert rows["core/gates/bypass_event.py"]["class"] == "shipped"
    assert rows["rust/ds-events/tools/gen_routes.py"]["class"] == "tooling"
    assert rows["templates/security/etl/parse_sarif.py"]["class"] == "shipped"
    assert rows["tests/unit/test_python_inventory.py"]["class"] == "test"


def _plan_text() -> str:
    return (REPO / pi.PLAN).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_the_plan_is_current_and_states_no_figure_by_hand(inventory):
    assert pi.plan_problems(REPO, inventory) == []
    live = pi.render_blocks(inventory, REPO)
    text = _plan_text()
    for name in live:
        assert f"<!-- pi:begin {name} " in text, name

    # Mutation: a figure typed in prose is reported.
    typed = text + "\nThere are 900 files left to port.\n"
    assert any("typed by hand" in f for f in pi.plan_problems(REPO, inventory, typed))
    # Mutation: a snapshot figure far from the code is reported; one within the tolerance is not.
    shipped_row = re.search(r"\| shipped \| python \| (\d+) \| (\d+) \|", text)
    assert shipped_row
    old = shipped_row.group(0)
    far = text.replace(old, old.replace(shipped_row.group(1), str(int(shipped_row.group(1)) * 3)))
    assert any("run --write" in f for f in pi.plan_problems(REPO, inventory, far))
    near = text.replace(old, old.replace(shipped_row.group(1), str(int(shipped_row.group(1)) + 2)))
    assert pi.plan_problems(REPO, inventory, near) == []
    # Mutation: a surface row dropped from a block is reported.
    row = next(ln for ln in text.splitlines() if ln.startswith("| `installer` |"))
    assert any(
        "different rows" in f
        for f in pi.plan_problems(REPO, inventory, text.replace(row + "\n", ""))
    )
    # Mutation: a block removed is reported.
    cut = re.sub(r"<!-- pi:begin reach .*?<!-- pi:end reach -->\n", "", text, flags=re.DOTALL)
    assert any("'reach' is missing" in f for f in pi.plan_problems(REPO, inventory, cut))


def test_the_plan_gives_a_verdict_for_every_gate_of_the_manifest():
    manifest = yaml.safe_load((REPO / "canonical/policies/pre-push.yaml").read_text("utf-8"))
    ids = [g["id"] for g in manifest["gates"]]
    section = (
        _plan_text().split("<!-- gate-verdicts:begin -->")[1].split("<!-- gate-verdicts:end -->")[0]
    )
    rows = re.findall(r"^\| `([^`]+)` \| (port|delete) \| .+ \|$", section, flags=re.MULTILINE)
    verdicts = [g for g, _ in rows]
    assert sorted(verdicts) == sorted(ids), "a gate has no verdict, or the table names one gone"
    assert len(verdicts) == len(set(verdicts)), "a gate has two verdicts"


def test_the_plan_names_the_steps_the_work_order_requires():
    text = _plan_text()
    assert text.index("**Step 0: freeze the oracle.**") < text.index("**Step 1:")
    for needle in (
        "DS_GOLDEN=check",
        "## What cannot be ported, and why",
        "## What depends on the SPARK decision",
        "K1 is decided",
        "No port work order and no deletion work order is filed",
    ):
        assert needle in text, needle


# ---------------------------------------------------------------------------------------------------
# The inventory is a function of the index, once per path, and refuses a merge in progress
# ---------------------------------------------------------------------------------------------------


def _run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "user.name=t",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _conflicted_repo(tmp_path: Path) -> Path:
    """A repository in the middle of a merge: ``tool.py`` is unmerged (stages 1, 2 and 3)."""
    repo = tmp_path / "conflicted"
    repo.mkdir()
    _run_git(repo, "init", "-q", "-b", "main")
    (repo / "tool.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
    (repo / "other.py").write_text("y = 1\n", encoding="utf-8", newline="\n")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-qm", "base")
    _run_git(repo, "switch", "-qc", "side")
    (repo / "tool.py").write_text("x = 2\n", encoding="utf-8", newline="\n")
    _run_git(repo, "commit", "-qam", "side")
    _run_git(repo, "switch", "-q", "main")
    (repo / "tool.py").write_text("x = 3\n", encoding="utf-8", newline="\n")
    _run_git(repo, "commit", "-qam", "main")
    assert _run_git(repo, "merge", "side", check=False).returncode != 0
    return repo


def test_an_unmerged_path_is_one_row_not_one_per_stage(tmp_path):
    """An unmerged path is listed by ``git ls-files`` once per stage. The inventory written in that
    state held the path three times (15 embedded-python files, 2397 lines, for 13 and 1731), and the
    committed copy was then stale against a clean index."""
    repo = _conflicted_repo(tmp_path)
    raw = subprocess.run(
        ["git", "ls-files", "-z"], cwd=repo, capture_output=True, check=True
    ).stdout.split(b"\0")
    assert raw.count(b"tool.py") == 3, "the repository must really be unmerged"
    assert pi.tracked_files(repo) == ["other.py", "tool.py"]
    assert pi.unmerged_paths(repo) == ["tool.py"]


def test_the_gate_and_write_refuse_while_the_index_is_unmerged(tmp_path):
    repo = _conflicted_repo(tmp_path)
    found = pi.problems(repo)
    assert (
        len(found) == 1 and "resolve the merge first" in found[0] and "tool.py" in found[0]
    ), found
    with pytest.raises(pi.UnmergedIndex, match="resolve the merge first"):
        pi.write(repo)
    assert not (repo / "canonical").exists(), "--write must not write anything"
    # Resolved, the refusal is gone and the rows are one each.
    (repo / "tool.py").write_text("x = 4\n", encoding="utf-8", newline="\n")
    _run_git(repo, "add", "-A")
    assert pi.unmerged_paths(repo) == []
    assert not any("resolve the merge first" in f for f in pi.problems(repo))
    paths = [r["path"] for r in pi.full(repo)["rows"]]
    assert sorted(paths) == sorted(set(paths))


def test_a_path_listed_twice_in_the_inventory_is_reported():
    """Mutation: the dedupe in ``tracked_files`` removed. Three stages of one path make three rows, and
    ``problems_in`` names the path; a caller that builds an inventory from a raw list is still caught.
    """
    files = ["tool.py", "tool.py", "tool.py", "other.py"]
    inv = pi.full(REPO, files, {"tool.py": "x = 1\n", "other.py": "y = 1\n"})
    found = pi.problems_in(inv, REPO)
    assert any(f.startswith("tool.py: appears 3 times") for f in found), found
    assert not any(f.startswith("other.py: appears") for f in found)
    once = pi.full(REPO, ["tool.py", "other.py"], {"tool.py": "x = 1\n", "other.py": "y = 1\n"})
    assert not any(" appears " in f for f in pi.problems_in(once, REPO))


def test_the_inventory_ignores_what_git_does_not_track_and_is_the_same_every_run(tmp_path):
    """Untracked and ignored files, a nested worktree directory and bytecode are not in the index, so
    they change nothing; two runs over the same index are byte-identical."""
    repo = tmp_path / "tidy"
    repo.mkdir()
    _run_git(repo, "init", "-q", "-b", "main")
    (repo / "tool.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
    (repo / ".gitignore").write_text("ignored/\n", encoding="utf-8", newline="\n")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-qm", "base")
    before = pi.dumps(pi.full(repo))
    assert pi.dumps(pi.full(repo)) == before, "two runs over one index differ"
    for junk in (
        "untracked.py",
        "ignored/hidden.py",
        ".claude/worktrees/wt-x/inner.py",
        "__pycache__/tool.cpython-312.pyc",
        "rust/target/debug/build.py",
    ):
        (repo / junk).parent.mkdir(parents=True, exist_ok=True)
        (repo / junk).write_text("z = 1\n", encoding="utf-8", newline="\n")
    assert pi.tracked_files(repo) == [".gitignore", "tool.py"]
    assert pi.dumps(pi.full(repo)) == before
