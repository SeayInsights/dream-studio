"""The Python inventory and the removal plan are generated from the checkout, and say so.

Operator direction 2026-12-29: all remaining Python is removed. ``core/gates/python_inventory.py``
classifies every Python-bearing tracked file, ``canonical/python-removal/shards/`` is what it
produces, and ``docs/architecture/python-removal-plan.md`` quotes it in generated tables. These tests
hold the three together: a Python file that no rule places fails, a committed shard that differs from
a fresh run fails (and the message names the paths), a table of the plan that differs from the code by
one fails, and a figure typed by hand in the plan fails in any phrasing. Each guard is also run against
a mutated input, so a guard that cannot fail is caught here.
"""

from __future__ import annotations

import ast
import functools
import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from core.gates import python_inventory as pi
from core.gates import python_inventory_plan as plan
from core.gates import python_inventory_rust as rs
from tests.unit import event_producers as ep
from tests.unit import event_producers_py as epy

REPO = Path(__file__).resolve().parents[2]
NOWHERE = Path("/no-such-repository-root")


@pytest.fixture(scope="module")
def inventory() -> dict:
    return pi.full(REPO)


@pytest.fixture(scope="module")
def committed() -> list[dict]:
    return pi.committed_rows(REPO)


def _git_ls(pattern: str) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z", pattern], cwd=REPO, capture_output=True, check=True
    ).stdout
    return sorted(p for p in out.decode("utf-8").split("\0") if p)


def _synthetic(files: dict[str, str]) -> dict:
    """An inventory over files held in memory: no repository, no disk."""
    return pi.full(NOWHERE, sorted(files), files)


def _row(inv: dict, path: str) -> dict:
    return next(r for r in inv["rows"] if r["path"] == path)


PYPROJECT = (
    '[project]\nname = "x"\n[project.scripts]\nds = "pkg.entry:main"\n'
    '[tool.setuptools.packages.find]\ninclude = ["pkg*"]\n'
)


# ---------------------------------------------------------------------------------------------------
# Task 1: every tracked Python file is classified
# ---------------------------------------------------------------------------------------------------


def test_every_tracked_python_file_is_classified(inventory, committed):
    """Every ``git ls-files '*.py'`` path has a class from a stated rule, in the code and in the
    committed shards; the generator refuses a file no rule places."""
    tracked = _git_ls("*.py")
    assert len(tracked) > 500, "the walk reached a stub, not the repository"
    by_path = {r["path"]: r for r in committed}
    missing = [p for p in tracked if p not in by_path]
    assert not missing, f"tracked Python files absent from {pi.SHARD_DIR}: {missing[:5]}"
    for p in tracked:
        row = by_path[p]
        assert row["kind"] == "python"
        assert row["class"] in ("shipped", "tooling", "test"), (p, row["class"])
        assert row["rule"] and row["owner"] and row["surface"] != "unclassified", p
    assert not [r for r in inventory["rows"] if r["class"] == "unclassified"]
    assert pi.problems_in(inventory, REPO) == []
    # Nothing in the committed shards is a file git no longer tracks.
    everything = set(_git_ls("*"))
    assert [r["path"] for r in committed if r["path"] not in everything] == []


def test_a_python_file_no_rule_places_fails_the_check(inventory):
    """Mutation: a new Python file under a directory no rule knows is unclassified, and the report
    names it. A file under a known package is classified and changes the shards instead, so growth
    is a reviewed diff either way."""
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
    assert pi.dumps_shards(grown) != pi.dumps_shards(inventory), "a new file must change a shard"

    gone = pi.full(REPO, [p for p in tracked if p != "core/gates/pre_push.py"])
    assert pi.dumps_shards(gone) != pi.dumps_shards(inventory), "a removed file must change a shard"


def test_the_committed_shards_equal_a_fresh_run(inventory):
    assert pi.read_shards(REPO) == pi.dumps_shards(
        inventory
    ), "the shards are stale: run `py -m core.gates.python_inventory --write`, review the diff"
    assert pi.dumps_shards(pi.full(REPO)) == pi.dumps_shards(inventory), "not deterministic"
    assert not (
        REPO / "canonical/python-removal/inventory.json"
    ).exists(), "the single file is gone"


def test_a_stale_inventory_is_reported(tmp_path):
    repo = tmp_path / "repo"
    (repo / pi.SHARD_DIR).mkdir(parents=True)
    (repo / pi.SHARD_DIR / "_root.jsonl").write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "tool.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    assert pi.tracked_files(repo) == [f"{pi.SHARD_DIR}/_root.jsonl", "tool.py"]
    found = pi.problems(repo)
    assert any("tool.py: no rule classifies" in f for f in found)
    assert any("is stale" in f for f in found)


def test_the_stale_message_prints_the_added_removed_and_changed_paths():
    head = '{"shard": "core"}\n'
    old = {
        "s/core.jsonl": head
        + '{"path": "core/a.py", "class": "shipped"}\n'
        + '{"path": "core/b.py", "class": "shipped"}\n'
        + '{"path": "core/c.py", "class": "shipped"}\n'
    }
    new = {
        "s/core.jsonl": head
        + '{"path": "core/a.py", "class": "shipped"}\n'
        + '{"path": "core/b.py", "class": "tooling"}\n'
        + '{"path": "core/d.py", "class": "shipped"}\n'
    }
    (message,) = pi.shard_problems(old, new)
    assert "added: core/d.py" in message
    assert "removed: core/c.py" in message
    assert "changed: core/b.py" in message
    assert "core/a.py" not in message
    assert pi.shard_problems(old, old) == []
    # A formatting-only difference is still a difference, and names every row it touches.
    reformatted = {"s/core.jsonl": old["s/core.jsonl"].replace(": ", ":")}
    (message,) = pi.shard_problems(old, reformatted)
    assert "changed: core/a.py, core/b.py, core/c.py" in message


# ---------------------------------------------------------------------------------------------------
# Item 7: two pull requests in different directories do not conflict
# ---------------------------------------------------------------------------------------------------

_BASE = {
    "pyproject.toml": (
        '[project]\nname = "x"\n[project.scripts]\nds = "interfaces.cli.ds_route:main"\n'
        "[tool.setuptools.packages.find]\n"
        'include = ["core*", "interfaces*", "spool*", "integrations*"]\n'
    ),
    "interfaces/__init__.py": "",
    "interfaces/cli/__init__.py": "",
    "interfaces/cli/ds.py": "def main():\n    pass\n",
    "interfaces/cli/repo_publication_readiness.py": "def main():\n    pass\n",
    "interfaces/cli/ds_route.py": (
        "from core.work_orders import base\nfrom core.prd import base as r\nfrom core.event_store import base as e\n"
        "from core.verified_runs import base as v\nfrom core.projections import base as p\n"
        "from core.analytics import base as a\nfrom interfaces.cli import ds\nfrom spool import ingestor\n"
        "from integrations.mcp import app as mcp\nfrom integrations.run_api import app as api\n\n\ndef main():\n    pass\n"
    ),
    "spool/__init__.py": "",
    "spool/ingestor.py": "def ingest():\n    pass\n",
    "integrations/__init__.py": "",
    "integrations/mcp/__init__.py": "",
    "integrations/mcp/app.py": "def main():\n    pass\n",
    "integrations/run_api/__init__.py": "",
    "integrations/run_api/app.py": "def main():\n    pass\n",
    "core/__init__.py": "",
    "core/gates/__init__.py": "",
    "core/gates/pre_push.py": "def main():\n    pass\n",
    ".github/workflows/ci.yml": "jobs:\n  gate:\n    steps:\n      - run: python -m core.gates.pre_push\n",
    "core/prd/__init__.py": "",
    "core/prd/base.py": "x = 1\n",
    "core/work_orders/__init__.py": "",
    "core/work_orders/base.py": "x = 1\n",
    "core/event_store/__init__.py": "",
    "core/event_store/base.py": "x = 1\n",
    "core/verified_runs/__init__.py": "",
    "core/verified_runs/base.py": "x = 1\n",
    "core/projections/__init__.py": "",
    "core/projections/base.py": "x = 1\n",
    "core/analytics/__init__.py": "",
    "core/analytics/base.py": "x = 1\n",
    "tests/__init__.py": "",
    "rust/Cargo.toml": '[workspace]\nmembers = ["ds-cli", "ds-events"]\n',
}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "user.name=t",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.autocrlf=false",
            *args,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _scratch_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "scratch"
    for rel, text in _BASE.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8", newline="\n")
    assert _git(repo, "init", "-q", "-b", "main").returncode == 0
    _git(repo, "add", "-A")
    template = ["# plan\n"]
    names = list(plan.render_blocks(pi.full(repo), repo))
    for name in names:
        template.append(
            f"\n## {name}\n\nSome words about {name}.\n\n<!-- pi:begin {name} (generated) -->\n\n"
            f"<!-- pi:end {name} -->\n"
        )
    plan_path = repo / pi.PLAN
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text("".join(template), encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    pi.write(repo)
    _git(repo, "add", "-A")
    assert _git(repo, "commit", "-qm", "base").returncode == 0
    assert pi.problems(repo) == [], pi.problems(repo)
    return repo


def _change(repo: Path, branch: str, files: dict[str, str]) -> set[str]:
    """Commit ``files`` on a branch from ``main`` with the inventory rewritten; the files it touched."""
    assert _git(repo, "checkout", "-q", "-b", branch, "main").returncode == 0
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    pi.write(repo)
    _git(repo, "add", "-A")
    assert _git(repo, "commit", "-qm", branch).returncode == 0
    names = _git(repo, "diff", "--name-only", "main", branch).stdout.split()
    assert _git(repo, "checkout", "-q", "main").returncode == 0
    return set(names)


def test_two_changes_in_different_directories_do_not_conflict(tmp_path):
    """A test added under tests/unit, a module added to the MCP server, and a module added to the event
    store, each on its own branch with ``--write`` run: the shards each branch rewrites are different
    files, the plan rows are different rows, git merges all three without a conflict, and the merged
    tree is current without another ``--write``."""
    repo = _scratch_repo(tmp_path)
    a = _change(
        repo,
        "a-test",
        {
            "tests/unit/__init__.py": "",
            "tests/unit/test_base.py": "from core.work_orders import base\n",
        },
    )
    b = _change(
        repo,
        "b-mcp",
        {
            "integrations/mcp/tools.py": "x = 1\n",
            "integrations/mcp/app.py": "from integrations.mcp import tools\n\n\ndef main():\n    pass\n",
        },
    )
    c = _change(
        repo,
        "c-events",
        {
            "core/event_store/extra.py": "x = 1\n",
            "core/event_store/base.py": "from core.event_store import extra\n",
        },
    )
    shards = lambda names: {n for n in names if n.startswith(pi.SHARD_DIR)}  # noqa: E731
    assert shards(a) and shards(b) and shards(c)
    assert (
        not (shards(a) & shards(b)) and not (shards(a) & shards(c)) and not (shards(b) & shards(c))
    )
    assert pi.PLAN not in a, "a test file is not a row of the plan"
    assert b & c <= {pi.PLAN}, "only the plan may be written by both, and on different rows"
    for branch in ("a-test", "b-mcp", "c-events"):
        merged = _git(repo, "merge", "--no-edit", branch)
        assert merged.returncode == 0, merged.stdout + merged.stderr
    assert pi.problems(repo) == []


def test_two_files_added_to_one_surface_merge_to_a_current_base(tmp_path):
    """The verifier's case. ``core/work_orders`` and ``core/prd`` are both the surface ``authority``, in
    different shards. A plan with a 'shipped files' column or an effort count had both branches rewrite
    that one line (65 to 66), merged them without a conflict to 66 where the code says 67, and left the
    base failing the gate until someone ran ``--write``. The plan holds no per-edit number now, so the
    merge is clean and the gate passes on it with no ``--write``."""
    repo = _scratch_repo(tmp_path)
    base_plan = (repo / pi.PLAN).read_text(encoding="utf-8")
    assert pi.surface_of("core/work_orders/extra.py") == pi.surface_of("core/prd/extra.py")
    d = _change(
        repo,
        "d-orders",
        {
            "core/work_orders/extra.py": "x = 1\n",
            "core/work_orders/base.py": "from core.work_orders import extra\n",
        },
    )
    e = _change(
        repo,
        "e-prd",
        {"core/prd/extra.py": "x = 1\n", "core/prd/base.py": "from core.prd import extra\n"},
    )
    assert pi.PLAN not in d | e, "adding a module to an existing surface must not edit the plan"
    for branch in ("d-orders", "e-prd"):
        merged = _git(repo, "merge", "--no-edit", branch)
        assert merged.returncode == 0, merged.stdout + merged.stderr
    assert pi.problems(repo) == [], "the merged base must be current without another --write"
    assert (repo / pi.PLAN).read_text(encoding="utf-8") == base_plan


def test_no_generated_block_carries_a_number_that_an_edit_moves(inventory):
    """The plan states no total, so no table cell is a bare number and no block says '<n> <noun>'. The
    counts are in ``--report``."""
    blocks = plan.render_blocks(inventory, REPO)
    for name, body in blocks.items():
        assert not re.search(r"\|\s*\d+\s*(?:\||$)", body, re.MULTILINE), name
        assert plan.prose_figures(body, blocks, inventory) == [], name
    report = plan.headline(inventory, REPO)
    assert "[effort]" in report and "[ds-commands]" in report and "[classes]" in report


# ---------------------------------------------------------------------------------------------------
# Task 2: every shipped surface names its replacement or "none yet"
# ---------------------------------------------------------------------------------------------------


def test_every_shipped_surface_names_its_replacement_or_none_yet(inventory):
    workspace = {p.name for p in (REPO / "rust").iterdir() if (p / "Cargo.toml").is_file()}
    surfaces = {s["surface"]: s for s in pi.surface_table(inventory)}
    shipped = {r["surface"] for r in inventory["rows"] if r["class"] == "shipped"}
    assert shipped, "no shipped rows"
    for sid in shipped:
        assert sid in surfaces, f"shipped surface {sid} is not in the table"
        s = surfaces[sid]
        names = [c.strip() for c in s["replacement"].split(",")]
        assert (
            names == ["none yet"] or s["replacement"].startswith("n/a") or set(names) <= workspace
        ), (
            sid,
            s["replacement"],
        )
        assert (
            s["replacement"] in ("none yet",) or s["replacement"].startswith("n/a") or s["crates"]
        ), sid
        assert s["named"] in ("all", "some", "none", "n/a"), sid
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
    # Generated from the code, and exactly what the plan says: no tolerance.
    assert plan.plan_problems(REPO, inventory) == []
    manifest = yaml.safe_load((REPO / "canonical/policies/pre-push.yaml").read_text("utf-8"))
    assert [g["id"] for g in inventory["gates"]] == [g["id"] for g in manifest["gates"]]


def test_a_surface_naming_a_crate_that_does_not_exist_fails(inventory):
    bad = json.loads(json.dumps(inventory))
    for r in bad["rows"]:
        if r["surface"] == "mcp-server" and r["class"] == "shipped":
            r["rust"] = ["ds-not-a-crate"]
    assert any("not in the workspace" in f for f in pi.problems_in(bad, REPO))


def test_the_surface_table_says_what_a_named_crate_leaves_out(inventory):
    """``ds-native`` is real Rust that the Python harness starts as ``ds-rs``. Its README row has three
    reference cells: containment and egress name no Python function, the AST index ports one module.
    All three are read, not the first. ``spool-daemon`` names ``ds-spool`` but no crate names the loop
    that runs it. Both are generated, from the README row and from the code."""
    surfaces = {s["surface"]: s for s in pi.surface_table(inventory)}
    verified = " ".join(surfaces["verified-runs"]["partial"])
    assert "ds-native" in verified and "sidecar" in verified and "native" in verified
    assert "it ports only pyfunctions" in verified, verified
    spool = " ".join(surfaces["spool-daemon"]["partial"])
    assert "no Rust daemon loop" in spool and "core/projections/runner.py" in spool
    assert "daemon loop" in " ".join(surfaces["projections"]["partial"])
    assert surfaces["verified-runs"]["replacement"] == "ds-native"
    rows = {r["path"]: r for r in inventory["rows"]}
    assert rows["core/verified_runs/pyfunctions.py"]["rust"] == ["ds-native"]
    assert rows["core/verified_runs/isolation.py"]["rust"] == []

    # A README row of the same shape, planted: the sidecar marker needs a ``ds-rs`` caller, the port
    # needs the second reference cell, and each of them is read.
    files = {
        "pyproject.toml": '[project]\nname = "x"\n[tool.setuptools.packages.find]\ninclude = ["core*", "interfaces*"]\n',
        "interfaces/__init__.py": "",
        "interfaces/cli/__init__.py": "",
        "interfaces/cli/ds.py": "from core.verified_runs import isolation, native, pyfunctions\n",
        "core/__init__.py": "",
        "core/verified_runs/__init__.py": "",
        "core/verified_runs/isolation.py": "x = 1\n",
        "core/verified_runs/pyfunctions.py": "x = 1\n",
        "core/verified_runs/native.py": '"""Starts ds-rs."""\nx = "ds-rs"\n',
        "rust/README.md": "| `ds-native` | contain | none: new for the harness, whose `isolation.py` "
        "is clone-based | `ds-native/tests/contain.rs` the contain tests | "
        "`core/verified_runs/pyfunctions.py` (Python) | `ast_units.rs` |\n",
    }
    inv = _synthetic(files)
    marker = " ".join(inv["partial"].get("verified-runs", []))
    assert "sidecar" in marker and "it ports only pyfunctions" in marker, marker
    by = {r["path"]: r for r in inv["rows"]}
    assert by["core/verified_runs/pyfunctions.py"]["rust"] == ["ds-native"]
    first_cell_only = dict(
        files,
        **{
            "rust/README.md": files["rust/README.md"].split(
                " | `core/verified_runs/pyfunctions.py`"
            )[0]
            + " |\n"
        },
    )
    again = _synthetic(first_cell_only)
    assert "it ports no Python function" in " ".join(again["partial"].get("verified-runs", []))
    assert {r["path"]: r for r in again["rows"]}["core/verified_runs/pyfunctions.py"]["rust"] == []
    ported = dict(
        files,
        **{
            "rust/README.md": files["rust/README.md"].replace(
                "none: new", "`core/verified_runs/isolation.py`: new"
            )
        },
    )
    assert not _synthetic(ported)["partial"].get("verified-runs")
    quiet = dict(files, **{"core/verified_runs/native.py": "x = 1\n"})
    assert not _synthetic(quiet)["partial"].get("verified-runs")


def test_a_shipped_rust_file_that_starts_python_is_not_filed_as_a_parity_test():
    """A planted Rust file under ``src`` that starts an interpreter in code that ships had the surface
    ``rust-oracle-tests`` (the glob for ``rust/*/src/*``). It is unclassified, and the gate names it, so
    somebody decides what it is; only the two files of ``user-project-python`` are placed."""
    planted = 'fn run() { std::process::Command::new("python3").arg("-c").arg("1"); }\n'
    inv = _synthetic({"rust/ds-newcrate/src/lib.rs": planted})
    (row,) = [r for r in inv["rows"] if r["path"] == "rust/ds-newcrate/src/lib.rs"]
    assert (row["kind"], row["class"]) == ("rust-spawns-python", "shipped")
    assert row["surface"] == "unclassified"
    assert any(
        f.startswith("rust/ds-newcrate/src/lib.rs: no surface") for f in pi.problems_in(inv, REPO)
    )
    in_tests = _synthetic({"rust/ds-newcrate/tests/p.rs": planted})
    assert [r["surface"] for r in in_tests["rows"]] == ["rust-oracle-tests"]
    only_test_module = "#[cfg(test)]\nmod tests {\n" + planted + "}\n"
    placed = _synthetic({"rust/ds-newcrate/src/lib.rs": only_test_module})
    assert [(r["class"], r["surface"]) for r in placed["rows"]] == [("test", "rust-oracle-tests")]


def test_rust_that_runs_the_users_tests_is_its_own_surface(inventory):
    """``rust/ds-cli/src/main.rs`` and ``rust/ds-checks/src/executor.rs`` ship, and read ``DS_PYTHON``
    to run the user's project tests; they are not golden recorders. The catch-all that put them there
    is gone: a Rust file no surface names is reported."""
    for path in ("rust/ds-cli/src/main.rs", "rust/ds-checks/src/executor.rs"):
        row = _row(inventory, path)
        assert (row["class"], row["surface"]) == ("shipped", "user-project-python"), path
    for r in inventory["rows"]:
        if r["surface"] == "golden-recorders":
            assert r["class"] in ("tooling", "test"), r["path"]
            assert r["class"] == "tooling" or "/tests/" in r["path"], r["path"]
        if (
            r["kind"] == "rust-spawns-python"
            and "tests" in r["path"].split("/")
            and not r["path"].startswith("rust/ds-golden/")
        ):
            assert r["surface"] == "rust-oracle-tests", r["path"]
    assert (
        pi.surface_of("rust/ds-new/build.rs") is None
    ), "no catch-all: a new kind of file is reported"


def test_the_mitigation_templates_are_advice_not_embedded_python(inventory):
    """All of ``templates/security/mitigations`` is classified alike: its commands are strings a report
    shows to a person. Before, the files that quote ``python -c`` were embedded Python and the others
    were not."""
    files = [
        p for p in _git_ls("templates/security/mitigations/*") if p.endswith((".yaml", ".yml"))
    ]
    assert len(files) > 2
    for path in files:
        text = (REPO / path).read_text(encoding="utf-8")
        assert pi.python_bearing(path, text) is None, path
        assert not [r for r in inventory["rows"] if r["path"] == path], path
    quoting = [p for p in files if "python -c" in (REPO / p).read_text(encoding="utf-8")]
    assert quoting, "the mutation needs a file that quotes `python -c`"
    # Mutation: the same text one directory over is embedded Python by the old rule.
    moved = pi.python_bearing(
        "templates/security/other/" + Path(quoting[0]).name,
        "verification_test:\n  command: [python, -m, x]\n",
    )
    assert moved == "embedded-python"


# ---------------------------------------------------------------------------------------------------
# Task 3: every test file has a disposition, decided per test
# ---------------------------------------------------------------------------------------------------


def test_every_test_file_has_a_disposition(inventory, committed):
    tracked = [p for p in _git_ls("tests/*.py")]
    by_path = {r["path"]: r for r in committed}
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
    # The counts are printed (the plan does not carry them) and equal the rows'.
    printed = plan.headline(inventory, REPO)
    assert f"port={counts['port']} freeze={counts['freeze']} retire={counts['retire']}" in printed


def test_the_disposition_rules_decide_in_the_stated_order(inventory):
    rows = {r["path"]: r for r in inventory["rows"]}
    assert rows["tests/conftest.py"]["disposition_rule"].startswith("D1")
    assert rows["tests/conftest.py"]["disposition"] == "retire"
    tooling_tests = [
        r
        for r in rows.values()
        if r["kind"] == "python" and r.get("disposition_rule", "")[:2] == "D2"
    ]
    assert tooling_tests and all(rows[t["subject"]]["class"] == "tooling" for t in tooling_tests)
    stated = {key: disposition for key, disposition, _ in pi.DISPOSITION_RULES}
    for r in rows.values():
        if r["kind"] == "python" and r["class"] == "test":
            assert r["disposition"] == stated[r["disposition_rule"][:2]], r["path"]
    # D3 is evidence from an oracle, not a mention: its subject is executed by a recorder or a Rust test,
    # and the test takes a name the oracle takes.
    for r in rows.values():
        if r["kind"] == "python" and r.get("disposition_rule", "")[:2] == "D3":
            assert rows[r["subject"]]["oracle"], r["path"]
        if r["kind"] == "python" and r.get("disposition_rule", "")[:2] == "D5":
            assert rows[r["subject"]]["class"] == "shipped", r["path"]


def test_a_test_that_only_mentions_the_port_is_not_frozen(inventory):
    """D1 used to be a text match for ds-rs, ds_route, DS_GOLDEN and regen-golden, so a test that
    mentioned them was frozen. These test the repository's documents, the inventory itself, or a path
    in prose; none executes an oracle."""
    rows = {r["path"]: r for r in inventory["rows"]}
    for path in (
        "tests/unit/test_python_inventory.py",
        "tests/unit/test_golden_fixtures_hygiene.py",
        "tests/unit/test_rust_tests_clean_env.py",
        "tests/unit/test_docs_name_only_existing_paths.py",
    ):
        assert rows[path]["disposition"] != "freeze", path
    assert rows["tests/unit/test_golden_fixtures_hygiene.py"]["disposition_rule"].startswith("D4")
    assert rows["tests/unit/test_python_inventory.py"]["disposition_rule"].startswith("D2")


def test_the_disposition_is_decided_per_test_not_per_module():
    """Two tests of one module, and a module a README names. The module is executed by a recorder and by
    a Rust test's embedded Python, but only for the names they take."""
    files = {
        "pyproject.toml": PYPROJECT,
        "pkg/__init__.py": "",
        "pkg/entry.py": "from pkg import ported, readme_only, rustrun\n\n\ndef main():\n    pass\n",
        "pkg/ported.py": "def recorded():\n    pass\n\n\ndef other():\n    pass\n",
        "pkg/readme_only.py": "def f():\n    pass\n",
        "pkg/rustrun.py": "def g():\n    pass\n\n\ndef h():\n    pass\n",
        "scripts/tool.py": "x = 1\n",
        "rust/ds-x/tools/rec.py": "from pkg.ported import recorded\n\nrecorded()\n",
        "rust/ds-x/tests/parity.rs": (
            'fn t() { let py = std::env::var("DS_PYTHON"); run("from pkg.rustrun import g\\ng()"); }\n'
        ),
        "rust/README.md": "| `ds-x` | ports | `pkg/readme_only.py` | `ds-x/tests/parity.rs` |\n",
        "docs/x.md": "words\n",
        "tests/__init__.py": "",
        "tests/conftest.py": "x = 1\n",
        "tests/unit/__init__.py": "",
        "tests/unit/test_recorded.py": "from pkg.ported import recorded\n\n\ndef test_a():\n    assert recorded() == 1\n",
        "tests/unit/test_other.py": "from pkg.ported import other\n\n\ndef test_a():\n    assert other() == 1\n",
        "tests/unit/test_readme_only.py": "from pkg.readme_only import f\n\n\ndef test_a():\n    assert f() == 1\n",
        "tests/unit/test_rust_run.py": "from pkg.rustrun import g\n\n\ndef test_a():\n    assert g() == 1\n",
        "tests/unit/test_rust_run_other.py": "from pkg.rustrun import h\n\n\ndef test_a():\n    assert h() == 1\n",
        # The module is only how this test sets something up: it is not what the test is about.
        "tests/unit/test_setup_only.py": (
            "from pkg.ported import recorded\n\n\ndef test_a():\n    conn = recorded()\n"
            "    assert conn.execute('x') == 1\n"
        ),
        "tests/unit/test_setup_in_a_fixture.py": (
            "import pytest\nfrom pkg.ported import recorded\n\n\n@pytest.fixture\n"
            "def db():\n    return recorded()\n\n\ndef test_a(db):\n    assert db is not None\n"
        ),
        # Named by the file name: about the module even though no assertion mentions it.
        "tests/unit/test_rustrun_behaviour.py": (
            "from pkg.rustrun import g\n\n\ndef test_a():\n    g()\n"
        ),
        # Docstring names it.
        "tests/unit/test_something_else.py": (
            '"""The behaviour of rustrun, end to end."""\nfrom pkg.rustrun import g\n\n\n'
            "def test_a():\n    g()\n"
        ),
        # Guards the Python test machinery: it runs pytest itself.
        "tests/unit/test_collection.py": (
            "import subprocess, sys\n\n\ndef test_a():\n"
            "    subprocess.run([sys.executable, '-m', 'pytest', '--collect-only'])\n"
        ),
        "tests/unit/test_tool.py": "import scripts.tool\n\n\ndef test_a():\n    pass\n",
        "tests/unit/test_mentions.py": (
            '"""Runs ds-rs with DS_GOLDEN=check and regen-golden."""\n\n\ndef test_a():\n'
            '    assert "ds-rs" in "text about ds-rs, DS_GOLDEN and regen-golden"\n'
        ),
        "tests/unit/test_reads_docs.py": (
            'from pathlib import Path\n\nPAGE = Path("x") / "docs" / "x.md"\n\n\ndef test_a():\n    pass\n'
        ),
    }
    inv = _synthetic(files)
    got = {
        Path(r["path"]).stem: (r["disposition"], r["disposition_rule"][:2])
        for r in inv["rows"]
        if r["class"] == "test" and r["kind"] == "python"
    }
    assert got["conftest"] == ("retire", "D1")
    assert got["test_tool"] == ("retire", "D2")
    assert got["test_recorded"] == ("freeze", "D3"), "the recorder runs what this test uses"
    assert got["test_other"] == ("port", "D5"), "the same module, a name no oracle runs"
    assert got["test_readme_only"] == ("port", "D5"), "a README row is not an oracle"
    assert got["test_setup_only"] == ("port", "D6"), "a module used to set up is not the subject"
    assert got["test_setup_in_a_fixture"] == ("port", "D6")
    assert got["test_rustrun_behaviour"] == ("freeze", "D3"), "the file name says what it is about"
    assert got["test_something_else"] == ("freeze", "D3"), "the docstring says what it is about"
    assert got["test_collection"] == ("retire", "D4"), "it guards how the Python suite is collected"
    assert got["test_rust_run"] == ("freeze", "D3"), "a Rust test's embedded Python runs it"
    assert got["test_rust_run_other"] == ("port", "D5")
    assert got["test_mentions"] == ("port", "D6"), "a mention of the port is not a use of it"
    assert got["test_reads_docs"] == ("retire", "D4"), "it guards a document, not a behaviour"
    # Mutation: without the recorder, the same test is not frozen.
    without = {k: v for k, v in files.items() if k != "rust/ds-x/tools/rec.py"}
    again = {r["path"]: r for r in _synthetic(without)["rows"]}
    assert again["tests/unit/test_recorded.py"]["disposition"] == "port"


# ---------------------------------------------------------------------------------------------------
# Python-bearing detection
# ---------------------------------------------------------------------------------------------------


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


_NOTEBOOK = {
    "metadata": {"kernelspec": {"language": "python", "name": "python3"}},
    "cells": [
        {"cell_type": "markdown", "source": ["# title\n", "some prose, then import os\n"]},
        {"cell_type": "code", "source": ["import os\n", "print(os.getcwd())\n"], "outputs": []},
    ],
}


def test_pyw_ipynb_and_bash_files_are_inventoried(inventory):
    """A windowed script, a notebook and a bash script that run Python passed the gate with no row; the
    docstring and the task name ``.pyw``. An ``.ipynb`` is Python when its kernel is and a code cell has
    a line that is not a comment or a magic: the code cells are the program."""
    bearing = pi.python_bearing
    assert bearing("tools/app.pyw", "print(1)\n") == "python"
    assert bearing("tools/types.pyi", "x: int\n") == "python"
    assert bearing("tools/run.bash", "#!/bin/bash\npython -m pkg.mod\n") == "embedded-python"
    assert bearing("tools/run.zsh", "py tool.py\n") == "embedded-python"
    assert bearing("bin/run", "#!/usr/bin/env bash\npython -m pkg\n") == "embedded-python"
    assert bearing("tools/run.bash", "#!/bin/bash\n# python is used\necho hi\n") is None
    note = json.dumps(_NOTEBOOK)
    assert bearing("nb/a.ipynb", note) == "python-notebook"
    for mutant in (
        {
            **_NOTEBOOK,
            "cells": [_NOTEBOOK["cells"][0]],
        },  # prose with code-looking lines, no code cell
        {**_NOTEBOOK, "cells": [{"cell_type": "raw", "source": ["print(1)\n"]}]},
        {
            **_NOTEBOOK,
            "cells": [{"cell_type": "code", "source": ["%matplotlib inline\n", "# x\n"]}],
        },
        {**_NOTEBOOK, "metadata": {"kernelspec": {"language": "julia"}}},
    ):
        assert bearing("nb/a.ipynb", json.dumps(mutant)) is None, mutant
    assert bearing("nb/a.ipynb", "not json") is None

    # Through the build: the file gets a row, a class, and a failure when no rule places it.
    files = {
        "scripts/app.pyw": "print(1)\n",
        "scripts/run.bash": "#!/bin/bash\npython -m pkg.mod\n",
        "tests/unit/nb.ipynb": note,
        "notebooks/loose.ipynb": note,
        "elsewhere/app.pyw": "print(2)\n",
        "elsewhere/run.bash": "py x.py\n",
    }
    inv = _synthetic(files)
    rows = {r["path"]: r for r in inv["rows"]}
    assert (rows["scripts/app.pyw"]["kind"], rows["scripts/app.pyw"]["class"]) == (
        "python",
        "tooling",
    )
    assert rows["scripts/run.bash"]["kind"] == "embedded-python"
    assert (rows["tests/unit/nb.ipynb"]["kind"], rows["tests/unit/nb.ipynb"]["class"]) == (
        "python-notebook",
        "test",
    )
    reported = " ".join(pi.problems_in(inv, REPO))
    for loose in ("notebooks/loose.ipynb", "elsewhere/app.pyw", "elsewhere/run.bash"):
        assert (
            f"{loose}: no rule classifies" in reported or f"{loose}: no surface" in reported
        ), loose


# ---------------------------------------------------------------------------------------------------
# Item 1: Rust files that run Python through a helper
# ---------------------------------------------------------------------------------------------------


def _rust_sources() -> dict[str, str]:
    return {
        p: (REPO / p).read_text(encoding="utf-8", errors="replace")
        for p in _git_ls("*.rs")
        if "/golden/" not in p and not p.startswith("rust/target/")
    }


def test_the_helpers_are_found_in_the_sources_and_a_planted_user_of_each_is_flagged():
    """The helper names are not in the generator: they are found. For each one found in the real
    tree, plant a Rust file that calls it the way a test would and require that it is flagged; this
    is what kills a detector that matches only ``DS_PYTHON`` and ``Command::new("py")``."""
    sources = _rust_sources()
    found = rs.helpers(sources)
    names = {name for (_path, name) in found}
    assert {"usable_python", "golden", "when_checking", "Python"} <= names, names
    assert len(found) >= 6

    for (path, name), kind in sorted(found.items()):
        crate = rs.crate_of(path)
        if "common" in path.split("/") and "tests" in path.split("/"):
            planted = f"rust/{crate}/tests/zz_planted.rs"
            text = (
                f"mod common;\n#[test]\nfn t() {{\n    let _ = common::{name}(1);\n}}\n"
                if kind == "fn"
                else f"mod common;\nfn t(x: &common::{name}) {{}}\n"
            )
        else:
            ident = crate.replace("-", "_")
            planted = "rust/zz-planted/tests/zz_planted.rs"
            text = (
                f"use {ident}::{name};\nfn t() {{\n    {name}(1);\n}}\n"
                if kind == "fn"
                else f"use {ident}::{name};\nfn t(x: &{name}) {{}}\n"
            )
        hits = rs.run_python({**sources, planted: text})
        assert planted in hits and name in hits[planted].via, (path, name, kind)

    # The same planted file, with the call removed or the helper only named in a comment or a string,
    # is not flagged.
    for harmless in (
        "mod common;\nfn t() {}\n",
        "mod common;\n// common::usable_python(1);\nfn t() {}\n",
        'mod common;\nfn t() { let s = "common::usable_python(1)"; }\n',
        "fn usable_python() {}\nfn t() { usable_python(); }\n",  # a local function of the same name
    ):
        hits = rs.run_python({**sources, "rust/ds-authority/tests/zz_planted.rs": harmless})
        assert "rust/ds-authority/tests/zz_planted.rs" not in hits, harmless


def test_every_rust_file_that_calls_the_golden_helpers_is_reported(inventory):
    """An independent check of the scan on the real tree: any file that reaches the golden harness by
    name (``ds_golden`` in scope and a call to ``golden(`` or ``when_checking(``) runs the Python
    reference in check mode, so each must be a ``rust-spawns-python`` row."""
    listed = {r["path"] for r in inventory["rows"] if r["kind"] == "rust-spawns-python"}
    callers = []
    for path, text in _rust_sources().items():
        if path.startswith("rust/ds-golden/"):
            continue
        code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("//"))
        if "ds_golden" in code and re.search(
            r"(?<![\w.])(?:ds_golden::)?(?:golden|when_checking)\s*\(", code
        ):
            callers.append(path)
    assert len(callers) > 20, "the cross-check found too few callers to mean anything"
    assert [p for p in callers if p not in listed] == []
    # The plan's step 0 builds its conversion list from these rows, so it names every one.
    block = plan.render_blocks(inventory, REPO)["rust-python"]
    assert all(f"`{p}`" in block for p in callers)


def test_a_rust_file_in_a_cfg_test_module_is_a_test_not_shipped_code(inventory):
    row = _row(inventory, "rust/ds-cli/src/compat/pulse.rs")
    assert row["class"] == "test", "its only use of the golden helper is inside #[cfg(test)]"
    assert row["via"] == ["golden"]
    code = 'fn run() {}\n#[cfg(test)]\nmod tests {\n    fn t() { let p = std::env::var("DS_PYTHON"); }\n}\n'
    assert rs.run_python({"rust/ds-x/src/lib.rs": code})["rust/ds-x/src/lib.rs"].production is False
    shipping = code.replace("#[cfg(test)]\n", "")
    assert rs.run_python({"rust/ds-x/src/lib.rs": shipping})["rust/ds-x/src/lib.rs"].production


# ---------------------------------------------------------------------------------------------------
# Item 5: launch forms
# ---------------------------------------------------------------------------------------------------

_LAUNCH_FORMS = {
    "with_name": (
        "from pathlib import Path\n\nRUNNER = Path(__file__).with_name('target.py')\n",
        "pkg/target.py",
    ),
    "division chain": (
        "import subprocess, sys\nfrom pathlib import Path\n\n"
        "def main():\n    subprocess.run([sys.executable, str(Path('.') / 'pkg' / 'target.py')])\n",
        "pkg/target.py",
    ),
    "os.path.join": (
        "import os\n\nSCRIPT = os.path.join(os.path.dirname(__file__), 'target.py')\n",
        "pkg/target.py",
    ),
    "argv": (
        "import subprocess, sys\n\ndef main():\n    subprocess.run([sys.executable, 'pkg/target.py', '--x'])\n",
        "pkg/target.py",
    ),
    "command string": (
        "ADVICE = 'Run python pkg/target.py --dry-run to inspect backup candidates.'\n",
        "pkg/target.py",
    ),
    "-m list": (
        "import subprocess, sys\n\ndef main():\n    subprocess.run([sys.executable, '-m', 'pkg.target'])\n",
        "pkg/target.py",
    ),
    "-m in a string": ("HELP = 'py -m pkg.target --flag'\n", "pkg/target.py"),
    "runpy": ("import runpy\n\ndef main():\n    runpy.run_module('pkg.target')\n", "pkg/target.py"),
    "import_module bare name": (
        "import importlib\n\ndef main():\n    importlib.import_module('target')\n",
        "pkg/target.py",
    ),
    "bare import after sys.path": (
        "import sys\nsys.path.insert(0, 'pkg')\nimport target\n",
        "pkg/target.py",
    ),
    "__file__.replace": (
        "import subprocess, sys\n\nSIBLING = __file__.replace('entry.py', 'target.py')\n",
        "pkg/target.py",
    ),
}


@pytest.mark.parametrize("form", sorted(_LAUNCH_FORMS))
def test_a_module_started_without_an_import_is_live_and_says_who_starts_it(form):
    """Each launch form, on its own: the target is reached from the user entry (not ``none``), the row
    names its launcher, and the same entry module with the launch removed leaves it unreached."""
    entry_source, target = _LAUNCH_FORMS[form]
    base = {
        "pyproject.toml": PYPROJECT,
        "pkg/__init__.py": "",
        "pkg/target.py": "x = 1\n",
    }
    inv = _synthetic({**base, "pkg/entry.py": entry_source + "\n\ndef main():\n    pass\n"})
    row = _row(inv, target)
    assert (row["class"], row["reach"]) == ("shipped", "entry"), (form, row)
    assert row["launched_by"] == ["pkg/entry.py"], form
    assert target in plan.render_blocks(inv, NOWHERE)["launched"]

    mutant = _synthetic({**base, "pkg/entry.py": "def main():\n    pass\n"})
    assert _row(mutant, target)["reach"] == "none", form
    assert "launched_by" not in _row(mutant, target)


def test_a_mention_is_not_a_launch():
    """A docstring that names a module, a table of paths and a plain string are not launches: counting
    them would keep dead code alive and, worse, put a registry's contents in the 'live' list."""
    entry = (
        '"""Run python pkg/doc_only.py to see it."""\n\n'
        "REGISTRY = {'pkg/registry_only.py': 1, 'a': 'pkg/plain.py'}\n\n\n"
        "def main():\n    pass\n"
    )
    inv = _synthetic(
        {
            "pyproject.toml": PYPROJECT,
            "pkg/__init__.py": "",
            "pkg/entry.py": entry,
            "pkg/doc_only.py": "x = 1\n",
            "pkg/registry_only.py": "x = 1\n",
            "pkg/plain.py": "x = 1\n",
        }
    )
    for name in ("doc_only", "registry_only", "plain"):
        assert _row(inv, f"pkg/{name}.py")["reach"] == "none", name


def test_a_script_that_starts_a_packaged_module_makes_it_tooling_and_says_so():
    inv = _synthetic(
        {
            "pyproject.toml": PYPROJECT,
            "pkg/__init__.py": "",
            "pkg/entry.py": "def main():\n    pass\n",
            "pkg/helper.py": "x = 1\n",
            "scripts/check.py": (
                "import subprocess, sys\nsubprocess.run([sys.executable, 'pkg/helper.py'])\n"
            ),
        }
    )
    row = _row(inv, "pkg/helper.py")
    assert (row["class"], row["reach"], row["launched_by"]) == (
        "tooling",
        "tooling-command",
        ["scripts/check.py"],
    )


def test_a_module_reached_only_by_an_entry_root_table_fails(inventory, monkeypatch):
    """A registry entry is not a launch. ``ds_work_order.py`` was kept for months by an entry in
    ``USER_ENTRY_ROOTS`` that said "started by hand, as documented": nothing started it, the
    document named two commands that did not exist, and the packet system behind it was kept
    alive by the one entry. A module that only a registry reaches now fails ``problems_in``; there
    is no table of exceptions (the two entries it held, ``ds_entry.py`` and the hook emitter, were
    written and run by nothing and were deleted).

    Real repository first: no module is kept alive by a registry alone. Then the mutant: a dead
    module and its registration fails, and the same module started by something real does not.
    """
    assert pi.problems_in(inventory, REPO) == []
    assert inventory["registered_only"] == []

    files = {
        "pyproject.toml": PYPROJECT,
        "pkg/__init__.py": "",
        "pkg/entry.py": "def main():\n    pass\n",
        "pkg/dead.py": "def run():\n    pass\n",
    }
    # Unregistered it is plainly unreached; registered it is "reached", and the gate says the
    # registration is the only reason.
    before = _synthetic(files)
    assert _row(before, "pkg/dead.py")["reach"] == "none"
    assert before["registered_only"] == []
    for registry in (pi.USER_ENTRY_ROOTS, pi.TOOLING_ENTRY_ROOTS):
        monkeypatch.setitem(registry, "pkg.dead", "started by hand, documented in a guide")
        planted = _synthetic(files)
        assert planted["registered_only"] == ["pkg.dead"]
        found = pi._registration_problems(planted)
        assert len(found) == 1 and found[0].startswith("pkg.dead is reached only because"), found
        assert any(
            p.startswith("pkg.dead is reached only because") for p in pi.problems_in(planted, REPO)
        )
        monkeypatch.undo()

    # The same module started by something real needs no registration and raises nothing.
    monkeypatch.setitem(pi.USER_ENTRY_ROOTS, "pkg.dead", "started by hand")
    started = _synthetic({**files, "pkg/entry.py": "import pkg.dead\n\n\ndef main():\n    pass\n"})
    assert started["registered_only"] == []
    assert pi._registration_problems(started) == []


def test_the_four_modules_the_first_plan_called_unreferenced_are_live(inventory):
    """probe_runner.py (copied into a container by ``Path(__file__).with_name``), studio_backup.py
    (spawned with ``[sys.executable, script, "--cloud", "push"]``), runtime_recovery.py (run by
    scripts/docker_runtime_check.py and named in advice) and backfill_token_sessions.py
    (``importlib.import_module("backfill_token_sessions")``) are not deletion candidates."""
    four = {
        "core/verified_runs/probe_runner.py": "core/verified_runs/probe.py",
        "interfaces/cli/studio_backup.py": "core/config/state.py",
        "interfaces/cli/runtime_recovery.py": "scripts/docker_runtime_check.py",
        "interfaces/cli/backfill_token_sessions.py": "interfaces/cli/setup_steps.py",
    }
    blocks = plan.render_blocks(inventory, REPO)
    for path, launcher in four.items():
        row = _row(inventory, path)
        assert row["reach"] in ("entry", "tooling-command"), path
        assert launcher in row["launched_by"], (path, row.get("launched_by"))
        assert f"`{path}`" in blocks["launched"], path
        assert f"`{path}`" not in blocks["unreached"], path


_GATE_MANIFESTS = {
    "pre-push manifest": (
        "canonical/policies/pre-push.yaml",
        "gates:\n  - id: g\n    tier: blocking\n"
        "    command: [py, -m, pytest, tests/unit/test_gated.py, tests/unit/test_something.py, -q]\n"
        "    fail_hint: >\n      Also carries tests/unit/test_prose.py, which is only described here.\n",
    ),
    "workflow step": (
        ".github/workflows/ci.yml",
        "jobs:\n  t:\n    steps:\n      - run: python -m pytest tests/unit/test_gated.py "
        "tests/unit/test_something.py -q\n"
        "      # tests/unit/test_prose.py would run here\n",
    ),
}


@pytest.mark.parametrize("form", sorted(_GATE_MANIFESTS))
def test_a_test_a_gate_runs_that_is_named_for_a_module_makes_it_tooling(form):
    """The publication-boundary check is a test: the pre-push manifest and CI run
    ``tests/unit/test_repo_publication_readiness.py``, which runs the module over this repository, and
    that module's only caller is the test. A module reached that way is run by a gate and is not dead.
    It takes all three: a command (not prose) that runs the test, a test file named for the module,
    and an import of the module."""
    manifest_path, manifest = _GATE_MANIFESTS[form]
    base = {
        "pyproject.toml": PYPROJECT,
        "pkg/__init__.py": "",
        "pkg/entry.py": "def main():\n    pass\n",
        "pkg/gated.py": "x = 1\n",
        "pkg/prose.py": "x = 1\n",
        "pkg/ungated.py": "x = 1\n",
        "pkg/other.py": "x = 1\n",
        "tests/unit/test_gated.py": "from pkg import gated\n",
        "tests/unit/test_prose.py": "from pkg import prose\n",
        "tests/unit/test_ungated.py": "from pkg import ungated\n",
        "tests/unit/test_something.py": "from pkg import other\n",
        manifest_path: manifest,
    }
    inv = _synthetic(base)
    gated = _row(inv, "pkg/gated.py")
    assert (gated["class"], gated["reach"]) == ("tooling", "tooling-command"), (form, gated)
    for name in ("prose", "ungated", "other"):
        row = _row(inv, f"pkg/{name}.py")
        assert (row["class"], row["reach"]) == ("shipped", "tests-only"), (form, name, row)

    # Mutant: the manifest no longer runs the test, and the module is dead again.
    mutant = _synthetic({**base, manifest_path: "gates: []\njobs: {}\n"})
    assert _row(mutant, "pkg/gated.py")["reach"] == "tests-only", form
    # Mutant: the test is not named for the module (it still imports it and a gate still runs it).
    renamed = {k: v for k, v in base.items() if k != "tests/unit/test_gated.py"}
    renamed["tests/unit/test_checks.py"] = "from pkg import gated\n"
    renamed[manifest_path] = manifest.replace("test_gated.py", "test_checks.py")
    assert _row(_synthetic(renamed), "pkg/gated.py")["reach"] == "tests-only", form


def test_no_shipped_core_shared_or_spool_module_is_reached_by_nothing(inventory):
    """PYRM-0 step 1: code reachable from nothing, or from tests only, is dead and was deleted with its
    tests. What a launch, a gate or a workflow reaches was not: the publication-boundary check stays.
    """
    unreached = sorted(
        r["path"]
        for r in inventory["rows"]
        if r["kind"] == "python"
        and r["class"] == "shipped"
        and r.get("reach") in ("none", "tests-only")
        and r["path"].startswith(("core/", "shared/", "spool/"))
    )
    assert unreached == [], "a shipped core, shared or spool module that nothing runs"

    # Nothing that was reached was deleted: the module that the pre-push gate and CI reach through
    # tests/unit/test_repo_publication_readiness.py is still here, and the inventory says why it is live.
    row = _row(inventory, "core/release/repo_publication_readiness.py")
    assert (row["class"], row["reach"]) == ("tooling", "tooling-command")
    assert (REPO / "tests/unit/test_repo_publication_readiness.py").is_file()
    for path in (
        "core/verified_runs/probe_runner.py",
        "core/gates/pre_push.py",
        "interfaces/cli/studio_backup.py",
        "interfaces/cli/runtime_recovery.py",
        "interfaces/cli/backfill_token_sessions.py",
    ):
        assert (REPO / path).is_file(), f"{path} is reached by a launch and must not be deleted"
    # The packages that held only dead modules are gone, with nothing left behind in the wheel's list.
    for package in ("core/decisions", "core/learning", "core/research", "core/storage", "shared"):
        assert not (REPO / package / "__init__.py").exists(), package
    assert '"shared*"' not in (REPO / "pyproject.toml").read_text(encoding="utf-8")


def test_no_shipped_interfaces_cli_module_is_reached_by_nothing(inventory):
    """PYRM-0 step 1, the interfaces/cli half: a command module that no launch, gate, workflow, hook,
    skill or `ds` command runs is dead and was deleted with its tests. What is reached was not: the
    publication-readiness release command is run by the test the push gate runs for it.
    """
    unreached = sorted(
        r["path"]
        for r in inventory["rows"]
        if r["kind"] == "python"
        and r["class"] == "shipped"
        and r.get("reach") in ("none", "tests-only")
        and r["path"].startswith("interfaces/cli/")
    )
    assert unreached == [], "a shipped interfaces/cli module that nothing runs"

    # The deleted modules are gone, and with them the rows of the README that listed them.
    deleted = (
        "check_migrations",
        "init_security_state",
        "migrate_to_db",
        "resume_from_handoff",
        "session_analytics",
        "session_parser",
        "source_ranker",
    )
    readme = (REPO / "interfaces/cli/README.md").read_text(encoding="utf-8")
    for name in deleted:
        assert not (REPO / "interfaces/cli" / f"{name}.py").exists(), name
        assert f"`{name}.py`" not in readme, name
    listed = re.findall(r"^\| `([\w-]+\.py)` \|", readme, re.MULTILINE)
    assert listed and all((REPO / "interfaces/cli" / n).is_file() for n in listed)

    # Nothing that was reached was deleted. `ds work-order` runs through the authority-backed tree in
    # interfaces/cli/commands; the three ds_work_order modules were a second, file-backed command that
    # nothing started but a document, and were removed with the packet system (DEF-58).
    for module in ("ds_work_order", "ds_work_order_core", "ds_work_order_parser"):
        assert not (REPO / "interfaces/cli" / f"{module}.py").exists(), module
    # The publication-readiness runner is release tooling and the only caller of the evidence refresh.
    # No registry keeps it: the push gate runs the test named for it, which runs its `main`.
    row = _row(inventory, "interfaces/cli/repo_publication_readiness.py")
    assert (row["class"], row["reach"]) == ("tooling", "tooling-command")
    assert "interfaces/cli/repo_publication_readiness.py" in (
        REPO / "docs/PUBLICATION_BOUNDARY.md"
    ).read_text(encoding="utf-8").replace("\\", "/")
    for path in (
        "interfaces/cli/runtime_preflight.py",
        "interfaces/cli/studio_backup.py",
        "interfaces/cli/runtime_recovery.py",
        "interfaces/cli/backfill_token_sessions.py",
    ):
        assert (REPO / path).is_file(), f"{path} is reached by a launch and must not be deleted"


# ---------------------------------------------------------------------------------------------------
# Reachability, plan and figures
# ---------------------------------------------------------------------------------------------------


def test_reachability_separates_shipped_tooling_and_unreferenced(committed):
    rows = {r["path"]: r for r in committed}
    assert rows["interfaces/cli/ds_route.py"]["reach"] == "entry"
    assert rows["spool/ingestor.py"]["reach"] == "entry"
    # The runner is shipped by one fact: core/projects/standards.py tells a user project to run it.
    assert rows["core/gates/pre_push.py"]["class"] == "shipped"
    assert rows["core/gates/pre_push.py"]["launched_by"] == ["core/projects/standards.py"]
    # A module only a launched module imports is live but launched by nobody: no empty launcher list.
    assert all(r.get("launched_by", ["x"]) for r in rows.values())
    assert rows["core/gates/rule_enforcement.py"]["class"] == "tooling"
    # A gate library that shipped code imports is shipped, not tooling.
    assert rows["core/gates/bypass_event.py"]["class"] == "shipped"
    assert rows["rust/ds-events/tools/gen_routes.py"]["class"] == "tooling"
    assert rows["templates/security/etl/parse_sarif.py"]["class"] == "shipped"
    assert rows["tests/unit/test_python_inventory.py"]["class"] == "test"


def _plan_text() -> str:
    return (REPO / pi.PLAN).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_the_plan_is_current_and_states_no_figure_by_hand(inventory):
    assert plan.plan_problems(REPO, inventory) == []
    live = plan.render_blocks(inventory, REPO)
    text = _plan_text()
    for name in live:
        assert f"<!-- pi:begin {name} " in text, name

    # Mutation: a figure typed in prose is reported.
    typed = text + "\nThere are 900 files left to port.\n"
    assert any("typed by hand" in f for f in plan.plan_problems(REPO, inventory, typed))
    # Mutation: a row dropped from a block is reported.
    row = next(ln for ln in text.splitlines() if ln.startswith("| `installer` |"))
    assert any(
        "differs from the code" in f
        for f in plan.plan_problems(REPO, inventory, text.replace(row + "\n", ""))
    )
    # Mutation: a block removed is reported.
    cut = re.sub(
        r"<!-- pi:begin unreached .*?<!-- pi:end unreached -->\n", "", text, flags=re.DOTALL
    )
    assert any("'unreached' is missing" in f for f in plan.plan_problems(REPO, inventory, cut))


def test_every_block_of_the_plan_is_compared_exactly(inventory):
    """The old check allowed a quarter (floor of five): shipped python 446 to 540, gates 18 to 22, port
    324 to 400 all passed. Now a block is equal to the code or the plan is reported: change the last
    line of each block by one character, and each block is named."""
    text = _plan_text()
    live = plan.render_blocks(inventory, REPO)
    for name in live:
        m = re.search(
            rf"(?P<head><!-- pi:begin {name} [^\n]*-->\n)(?P<body>.*?)(?P<tail><!-- pi:end {name} -->)",
            text,
            re.DOTALL,
        )
        assert m
        lines = m.group("body").rstrip("\n").split("\n")
        lines[-1] += "x"
        mutated = text.replace(
            m.group(0), m.group("head") + "\n".join(lines) + "\n\n" + m.group("tail")
        )
        found = plan.plan_problems(REPO, inventory, mutated)
        assert any(f"block {name!r} differs from the code" in f for f in found), name
    assert "there is no tolerance" in text


def test_the_plan_names_the_undeclared_imports_and_the_cost_of_freeze(inventory):
    blocks = plan.render_blocks(inventory, REPO)
    undeclared = blocks["undeclared"]
    for needle in ("`pefile`", "pyelftools", "`duckdb`", "`dream_catalog`"):
        assert needle in undeclared, needle
    declared = yaml.safe_load((REPO / "pyproject.toml").read_text("utf-8")) if False else None
    assert declared is None
    pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    for dist in ("pefile", "pyelftools", "duckdb"):
        assert dist not in pyproject, f"{dist} is declared now: the table should not list it"
    text = _plan_text()
    assert "**What freeze costs.**" in text
    assert "loses every behaviour of the module that the" in text.replace("\n", " ").replace(
        "  ", " "
    ) or ("deleting the test loses" in text.replace("\n", " "))
    for step in ("0", "1", "2", "3", "4", "5", "7"):
        assert any(row[0] == step for row in plan.effort(inventory)), step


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
        "deletes\nonly what is on it",
    ):
        assert needle in text, needle
    step1 = text.split("**Step 1:")[1].split("**Step 2:")[0]
    assert "Only the modules in the" in step1 and "reached by nothing" in step1


# ---------------------------------------------------------------------------------------------------
# Item 3: the prose detector is structural
# ---------------------------------------------------------------------------------------------------

#: Phrasings the first version let through (the first six are the verifier's), and ones it caught.
_DODGES = [
    "77 of 155 ds commands run in Python.",
    "There are 594 test modules in the suite.",
    "About 594 python test files remain.",
    "1107 `.py` files are inventoried.",
    "The pre-push manifest has 18 pre-push gates.",
    "The wheel has 446 modules.",
    "That is over 160k lines of Python.",
    "594 test files",
    "27 gates",
    "1,107 python files",
    "There are two shipped surfaces with a design.",
    "gates: 18",
    "Roughly 40 packaged scripts do this.",
    "Files in the wheel: 446.",
    "The number of test files is 594.",
    "Test files total 594.",
    "Twenty-two gates run on a push.",
    "There are 594 test-modules.",
    "About ~594 testfiles remain.",
    "155 subcommands exist.",
    "There are 12 verbs.",
    "It has 40 entry points.",
]
_LABELS = [
    "Step 1: delete what nothing runs.",
    "Python 3.12 is the floor.",
    "Rules `D1` to `D6` decide it.",
    "The date is 2026-12-29.",
    "Draft 2020-12 of JSON Schema.",
    "Work order PYRM-0 files none of them.",
    "K1 is decided.",
    "Do this first, then the file list.",
    "A gate is one of the manifest's entries.",
]


@pytest.mark.parametrize("sentence", _DODGES)
def test_a_count_next_to_a_measured_noun_is_found_in_any_phrasing(inventory, sentence):
    blocks = plan.render_blocks(inventory, REPO)
    found = plan.prose_figures(f"Some intro.\n\n{sentence}\n", blocks, inventory)
    assert found, sentence


def _blocks_and_inventory(inventory):
    return plan.render_blocks(inventory, REPO), inventory


#: Written out here, not read from the generator: a word dropped from its set must fail a case.
_NUMBER_WORDS = (
    "two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred "
    "thousand dozen"
).split()
_LABEL_WORDS = ("step steps python py version v draft phase wo section rule rules no task").split()
_UNIT_NOUNS = (
    "file line gate command surface crate test function module package script dependency launcher "
    "recorder workflow manifest route group fixture directory row import library class subcommand "
    "verb entry wheel suite case"
).split()


def test_the_vocabulary_lists_here_are_the_generators():
    assert set(_NUMBER_WORDS) <= set(plan._NUMBER_WORDS)
    assert set(_LABEL_WORDS) <= set(plan._LABEL_BEFORE)
    assert set(_UNIT_NOUNS) <= set(plan.UNIT_NOUNS)


@pytest.mark.parametrize("word", _NUMBER_WORDS)
def test_every_number_word_is_a_number(inventory, word):
    blocks, inv = _blocks_and_inventory(inventory)
    assert plan.prose_figures(f"Intro.\n\n{word.capitalize()} gates fail.\n", blocks, inv), word
    assert plan.prose_figures(f"Intro.\n\n{word}-two gates fail.\n", blocks, inv) or word in (
        "hundred",
        "thousand",
        "dozen",
    ), word


@pytest.mark.parametrize("noun", _UNIT_NOUNS)
def test_every_measured_noun_is_a_noun(inventory, noun):
    blocks, inv = _blocks_and_inventory(inventory)
    plural = noun + ("es" if noun.endswith("s") else "s")
    assert plan.prose_figures(f"Intro.\n\nThere are 12 {plural} here.\n", blocks, inv), noun
    assert plan.prose_figures(f"Intro.\n\n{plural.capitalize()}: 12.\n", blocks, inv), noun


@pytest.mark.parametrize("label", _LABEL_WORDS)
def test_every_label_word_exempts_the_number_after_it(inventory, label):
    blocks, inv = _blocks_and_inventory(inventory)
    assert plan.prose_figures(f"Intro.\n\nSee {label} 3 files for the rest.\n", blocks, inv) == []
    assert plan.prose_figures("Intro.\n\nSee the 3 files for the rest.\n", blocks, inv)


@pytest.mark.parametrize("sentence", _LABELS)
def test_a_label_or_a_date_is_not_a_figure(inventory, sentence):
    blocks = plan.render_blocks(inventory, REPO)
    assert plan.prose_figures(f"Some intro.\n\n{sentence}\n", blocks, inventory) == [], sentence


def test_the_vocabulary_is_derived_from_the_tables(inventory):
    """A word added to a generated table's header is a noun the detector knows without being told."""
    blocks = plan.render_blocks(inventory, REPO)
    vocab = plan.vocabulary(blocks, inventory)
    for body in blocks.values():
        lines = body.splitlines()
        for i, ln in enumerate(lines[:-1]):
            if ln.startswith("|") and lines[i + 1].startswith("|---"):
                for word in re.findall(r"[A-Za-z][A-Za-z-]+", ln):
                    if plan._stem(word) not in {plan._stem(w) for w in plan._NOT_NOUNS}:
                        assert plan._stem(word) in vocab, word
    assert plan.prose_figures("Intro.\n\n12 widgets here.\n", blocks, inventory) == []
    blocks2 = {**blocks, "extra": "| Widgets | Name |\n|---|---|\n| 1 | a |\n"}
    assert plan.prose_figures("Intro.\n\n12 widgets here.\n", blocks2, inventory)


def test_the_plan_text_itself_has_no_hand_typed_figure(inventory):
    blocks = plan.render_blocks(inventory, REPO)
    assert plan.prose_figures(_plan_text(), blocks, inventory) == []


# ---------------------------------------------------------------------------------------------------
# Item 10: the pre-push runner does not type the gate count
# ---------------------------------------------------------------------------------------------------


def test_the_pre_push_runner_does_not_type_a_count_of_gates():
    source = (REPO / "core/gates/pre_push.py").read_text(encoding="utf-8")
    words = (
        "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
        "sixteen seventeen eighteen nineteen twenty"
    ).replace(" ", "|")
    typed = re.findall(rf"(?i)\b(?:\d+|{words})\s+(?:of\s+the\s+)?(?:\w+\s+)?gates\b", source)
    assert typed == [], "derive the count from the manifest, or leave it out"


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
    before = pi.dumps_shards(pi.full(repo))
    assert pi.dumps_shards(pi.full(repo)) == before, "two runs over one index differ"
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
    assert pi.dumps_shards(pi.full(repo)) == before


def test_python_dash_m_package_runs_its_main_module():
    """``python -m pkg`` runs ``pkg/__main__.py``, in a string of shipped code and in a command of a
    script; neither the package ``__init__`` nor the sibling modules are what it starts."""
    base = {
        "pyproject.toml": PYPROJECT,
        "pkg/__init__.py": "",
        "pkg/__main__.py": "x = 1\n",
        "pkg/entry.py": "def main():\n    pass\n",
    }
    shipped = _synthetic(
        {**base, "pkg/entry.py": "HELP = 'py -m pkg --flag'\n\n\ndef main():\n    pass\n"}
    )
    assert _row(shipped, "pkg/__main__.py")["reach"] == "entry"
    assert _row(shipped, "pkg/__main__.py")["launched_by"] == ["pkg/entry.py"]
    script = _synthetic({**base, "Makefile": "run:\n\tpython -m pkg\n"})
    assert _row(script, "pkg/__main__.py")["reach"] == "tooling-command"
    assert _row(_synthetic(base), "pkg/__main__.py")["reach"] == "none"


def test_a_project_entry_point_group_is_a_user_entry():
    """``[project.entry-points.<group>]`` and ``gui-scripts`` start a module no import reaches (a plugin a
    host program loads by name)."""
    toml = (
        PYPROJECT
        + '[project.gui-scripts]\nds-gui = "pkg.gui:main"\n'
        + '[project.entry-points."pytest11"]\nds = "pkg.plugin"\n'
        + '[project.entry-points."ds.hooks"]\nstart = "pkg.hooks:run"\n'
    )
    files = {
        "pyproject.toml": toml,
        "pkg/__init__.py": "",
        "pkg/entry.py": "def main():\n    pass\n",
        "pkg/gui.py": "x = 1\n",
        "pkg/plugin.py": "x = 1\n",
        "pkg/hooks.py": "x = 1\n",
        "pkg/orphan.py": "x = 1\n",
    }
    inv = _synthetic(files)
    for name in ("gui", "plugin", "hooks"):
        assert _row(inv, f"pkg/{name}.py")["reach"] == "entry", name
    assert _row(inv, "pkg/orphan.py")["reach"] == "none"


# ---------------------------------------------------------------------------------------------------
# What names an interpreter, in Rust and in scripts
# ---------------------------------------------------------------------------------------------------

_RUST_RUNS = {
    "Command::new py": 'fn f() { Command::new("py"); }',
    "Command::new python3.12": 'fn f() { std::process::Command::new("python3.12"); }',
    "absolute python.exe": 'fn f() { Command::new("C:\\\\Python312\\\\python.exe"); }',
    "absolute unix path": 'fn f() { Command::new("/usr/bin/python3"); }',
    "command helper": 'fn f() { hermetic::command("py"); }',
    "arg": 'fn f() { cmd.arg("python3").arg("-c"); }',
    "argv array": 'fn f() { let a = ["python", "-m", "pytest"]; }',
    "format string": 'fn f(v: u8) { let exe = format!("python{}", v); }',
    "shell command line": 'fn f() { Command::new("sh").arg("-c").arg("python3 -c 1"); }',
    "env name": 'fn f() { std::env::var("DS_PYTHON"); }',
    "env constant": 'const DS_PYTHON: &str = "x"; fn f() { let _ = DS_PYTHON; }',
}
_RUST_MENTIONS = {
    "message": 'fn f() { eprintln!("python missing: set DS_PYTHON"); }',
    "language name": 'fn f(l: &str) -> bool { l == "python" }',
    "language arm": 'fn f(l: Lang) -> &str { match l { Lang::Python => "python", _ => "" } }',
    "language list": 'fn f() { let l = ["python", "rust", "go"]; }',
    "language lookup": 'fn f() { let l = Lang::from_name("python"); let m = Some("python"); }',
    "constructor of another type": 'fn f() { Scenario::new("py", 1); }',
    "raw string": 'fn f() { let s = r#"Command::new("py")"#; }',
    "raw string with quotes": 'fn f() { let s = r##"x "python3 -c 1" y"##; }',
    "line comment": '// Command::new("py")\nfn f() {}',
    "block comment": '/* Command::new("py") */ fn f() {}',
    "sentence": 'fn f() { let s = "run python -m pytest first"; }',
}


@pytest.mark.parametrize("name", sorted(_RUST_RUNS))
def test_a_rust_interpreter_is_found_in_each_form(name):
    code = _RUST_RUNS[name]
    assert rs.names_interpreter(code), name
    assert pi.python_bearing("rust/ds-x/src/lib.rs", code) == "rust-spawns-python"
    # Mutation: the same text in a comment is nothing.
    assert not rs.names_interpreter("\n".join("// " + ln for ln in code.splitlines())), name


@pytest.mark.parametrize("name", sorted(_RUST_MENTIONS))
def test_a_rust_mention_of_python_is_not_an_interpreter(name):
    assert not rs.names_interpreter(_RUST_MENTIONS[name]), name


def test_a_helper_in_tests_common_is_visible_only_to_the_tests_that_declare_the_module():
    """The visibility rule: ``rust/<crate>/tests/common/mod.rs`` is seen by the test files of that crate
    that say ``mod common;``, never by another crate's, nor by a file that does not declare it."""
    helper = 'pub fn spawn_py() { std::process::Command::new("py"); }\n'
    files = {"rust/ds-a/tests/common/mod.rs": helper}
    user = "mod common;\nfn t() { common::spawn_py(); }\n"
    assert (
        "spawn_py"
        in rs.run_python({**files, "rust/ds-a/tests/x.rs": user})["rust/ds-a/tests/x.rs"].via
    )
    for path, text in (
        ("rust/ds-b/tests/x.rs", user),  # another crate has its own ``common``
        ("rust/ds-a/tests/y.rs", "fn t() { common::spawn_py(); }\n"),  # no ``mod common;``
        ("rust/ds-a/tests/z.rs", "mod common;\nfn t() { other::spawn_py(); }\n"),  # another path
        ("rust/ds-a/src/lib.rs", user),  # production code of the crate does not see tests/
    ):
        assert path not in rs.run_python({**files, path: text}), path
    # A private helper is not exported.
    private = {"rust/ds-a/tests/common/mod.rs": helper.replace("pub ", "")}
    assert "rust/ds-a/tests/x.rs" not in rs.run_python({**private, "rust/ds-a/tests/x.rs": user})


@pytest.mark.parametrize(
    "path,text",
    [
        ("tools/run.ksh", "python -m pkg.mod\n"),
        ("tools/run", "#!/bin/ksh\npython -m pkg.mod\n"),
        ("tools/run", "#!/usr/bin/env ksh\npython -m pkg.mod\n"),
        ("tools/run.sh", "set -e\ncd x && python tool.py\n"),
        ("tools/run.sh", 'if [ -z "$X" ]; then\n  py tool.py\nfi\n'),
        ("tools/run.sh", "result=$(python3 -c 'print(1)')\n"),
        ("tools/run.sh", 'exec python3 "$@"\n'),
        ("Makefile", "run:\n\t$(PYTHON) -m black .\n"),
        ("tools/Dockerfile", "RUN apt-get update && apt-get install -y python3\n"),
        ("tools/Dockerfile", 'CMD ["python", "x.py"]\n'),
        ("run.ps1", "& python tool.py\n"),
    ],
)
def test_a_script_that_runs_python_is_embedded_python(path, text):
    assert pi.python_bearing(path, text) == "embedded-python", (path, text)


@pytest.mark.parametrize(
    "path,text",
    [
        ("tools/run.sh", 'echo "install python first"\n'),
        ("tools/run.sh", "printf 'needs python 3.12\\n'\n"),
        ("tools/run.sh", "# python -m pkg\necho hi\n"),
        ("run.ps1", 'Write-Host "python is required"\n'),
        ("tools/run.ksh", "echo hello\n"),
        ("tools/run", "#!/bin/ksh\necho hello\n"),
    ],
)
def test_a_script_that_only_says_python_is_not_embedded_python(path, text):
    assert pi.python_bearing(path, text) is None, (path, text)


def test_a_notebook_whose_only_code_is_a_shell_escape_that_starts_python_is_a_notebook():
    def nb(*lines: str) -> str:
        cell = {"cell_type": "code", "source": list(lines)}
        return json.dumps({"metadata": {"kernelspec": {"language": "python"}}, "cells": [cell]})

    assert pi.python_bearing("n/a.ipynb", nb("!python -c 1\n")) == "python-notebook"
    assert pi.python_bearing("n/a.ipynb", nb("!py -3 tool.py\n")) == "python-notebook"
    assert pi.python_bearing("n/a.ipynb", nb("!ls\n", "%matplotlib inline\n")) is None
    assert pi.python_bearing("n/a.ipynb", nb("!echo python\n")) is None


# ---------------------------------------------------------------------------------------------------
# PYRM-S1C: a declared dependency nothing imports, and a file that names a Python file that is gone
# ---------------------------------------------------------------------------------------------------

_DECLARING = {
    "pyproject.toml": (
        '[project]\nname = "x"\ndependencies = ["PyYAML>=6", "pandas>=2"]\n'
        '[project.scripts]\nds = "pkg.entry:main"\n'
        '[tool.setuptools.packages.find]\ninclude = ["pkg*"]\n'
    ),
    "requirements.txt": "PyYAML>=6\npandas>=2\n",
    "requirements.lock": (
        "pandas==2.3.3\n    # via -r requirements.txt\n"
        "pyyaml==6.0.3\n    # via -r requirements.txt\n"
    ),
    "requirements-dev.txt": "-r requirements.txt\nblack>=24\nJinja2>=3.1\n",
    "pkg/__init__.py": "",
    "pkg/entry.py": "import yaml\n\n\ndef main():\n    return yaml.safe_load('a: 1')\n",
    "scripts/run.ps1": "py scripts/gone.py\n",
    "tests/test_x.py": "import jinja2\n",
}


def _dependency_problems(files: dict[str, str]) -> list[str]:
    inv = pi.full(NOWHERE, sorted(files), files)
    return plan.dependency_problems(inv, NOWHERE, files)


def test_no_declared_dependency_is_unimported_and_no_file_names_a_missing_python_file(inventory):
    # The checkout: nothing declared is unimported, nothing names a Python file that is not there.
    assert plan.dependency_problems(inventory, REPO) == []
    assert pi.problems(REPO) == [], "the inventory gate must be green on the checkout"

    # Mutation: the defects the work order removed, planted in a synthetic repository.
    found = _dependency_problems(_DECLARING)
    assert (
        "pyproject.toml declares pandas, which no shipped Python file imports; remove it "
        "(a library only the tests import belongs in requirements-dev.txt)"
    ) in found, found
    assert any(f.startswith("requirements.txt declares pandas") for f in found), found
    assert (
        "scripts/run.ps1 names the Python file scripts/gone.py, which is not tracked" in found
    ), found
    # The imported dependency is not reported, nor is the dev one (Jinja2 is imported by a test only).
    assert not any("PyYAML" in f or "Jinja2" in f or "black" in f for f in found), found

    # Repaired: the dependency is gone from every manifest, and the script names a file that exists.
    clean = dict(_DECLARING)
    clean["pyproject.toml"] = clean["pyproject.toml"].replace(', "pandas>=2"', "")
    clean["requirements.txt"] = "PyYAML>=6\n"
    clean["requirements.lock"] = "pyyaml==6.0.3\n    # via -r requirements.txt\n"
    clean["scripts/run.ps1"] = "py pkg/entry.py\n"
    assert _dependency_problems(clean) == []


def test_a_requirements_file_other_than_dev_and_an_optional_extra_are_declarations_too():
    """The semantic-search file declared a dependency nothing imported for as long as it existed; an
    extra of ``pyproject.toml`` is the same declaration by another name."""
    files = dict(_DECLARING)
    files["requirements-semantic.txt"] = "# optional\nsentence-transformers>=2.2\n"
    files["pyproject.toml"] += '[project.optional-dependencies]\nai = ["scikit-learn>=1.3"]\n'
    found = _dependency_problems(files)
    assert any(
        f.startswith("requirements-semantic.txt declares sentence-transformers") for f in found
    )
    assert any(f.startswith("pyproject.toml declares scikit-learn") for f in found)


def test_the_lock_must_match_what_requirements_txt_asks_for():
    base = dict(_DECLARING)
    base["scripts/run.ps1"] = "py pkg/entry.py\n"
    base["pyproject.toml"] = base["pyproject.toml"].replace(', "pandas>=2"', "")
    base["requirements.txt"] = "PyYAML>=6\n"
    # The lock still pins pandas, which nothing asks for.
    assert _dependency_problems(base) == [
        "requirements.lock pins pandas for requirements.txt, which does not ask for it"
    ]
    # requirements.txt asks for PyYAML and the lock does not pin it.
    base["requirements.lock"] = "pandas==2.3.3\n    # via -r requirements.txt\n"
    base["requirements.txt"] = "PyYAML>=6\npandas>=2\n"
    base["pyproject.toml"] = _DECLARING["pyproject.toml"]
    found = _dependency_problems(base)
    assert "requirements.txt asks for pyyaml, which requirements.lock does not pin" in found
    base["requirements.lock"] = _DECLARING["requirements.lock"]
    assert not any(
        f.startswith("requirements.lock") or "does not pin" in f for f in _dependency_problems(base)
    )


# ---------------------------------------------------------------------------------------------------
# DEF-61 / DEF-75: a registered event type has a producer, or says why it has none
# ---------------------------------------------------------------------------------------------------
#
# A registered type is a parity surface: a route in ``rust/ds-events/routes.json``, a ROUTE vector in
# ``kernel/spark/vectors.tsv`` and, for a type with required keys, a row of
# ``rust/ds-spool/required_keys.json`` all have to be ported and kept equal to the Python registry.
# After the hook-era emitters were deleted, types nothing writes stayed registered, and the port would
# have carried them for no reason.
#
# A PRODUCER IS A CALL THAT EMITS, in code a non-test entry point reaches (``tests/unit/event_producers.py``
# says exactly what counts, in Python and in Rust). DEF-61 counted a quoted name on a line that was not
# a read, and a docstring, a trailing comment, a set literal, a dict key, a ``.get``, a ``match`` arm, a
# Rust test module, the one writer a test calls and a file under ``docs/`` each defeated it.

_NO_EMITTER = (
    "no emit site remains in the tracked tree: its emitter was deleted with the hook-era modules "
    "(#997, #1010, #1076, #1112, #1152) or the type was only ever declared; retire it with its "
    "route, vector and required keys, as DEF-61 did for four"
)
_READ_NOT_WRITTEN = (
    "core/event_store/event_reader.py still queries it, but nothing emits it (the emitter went "
    "with the workflow engine modules, #1152); retire the type and the reader together"
)
_NO_TABLE = (
    "belonged to the preflight stack that migration 148 (WO-SCHEMALEAN) dropped; nothing emits "
    "it; retire it with its route and vector"
)


def _writer_gone(writer: str, readers: str) -> str:
    return (
        f"its only writer, {writer}, had no caller outside the tests and was deleted by DEF-75, so "
        f"nothing emits it ({readers}); retire the type with its route and vector (DEF-73)"
    )


_NOT_READ = "nothing reads it"

#: Registered types with no producer, each with its reason. A type leaves this table by gaining a
#: producer or by being retired; the test fails on a type that is in neither state, and on a row here
#: that no longer describes a producerless registered type.
PRODUCERLESS_EVENT_TYPES = {
    "project.registered": _NO_EMITTER,
    "project.updated": _NO_EMITTER,
    "preflight.created": _NO_TABLE,
    "preflight.status_changed": _NO_TABLE,
    "document.created": _NO_EMITTER,
    "document.updated": _NO_EMITTER,
    "document.archived": _NO_EMITTER,
    "system.task_status.updated": _NO_EMITTER,
    "session.lifecycle.started": _NO_EMITTER,
    "session.lifecycle.ended": _NO_EMITTER,
    "prompt.lifecycle.submitted": _NO_EMITTER,
    "prompt.lifecycle.validated": _NO_EMITTER,
    "token.consumption.recorded": _NO_EMITTER,
    "context.threshold.crossed": _NO_EMITTER,
    "skill.budget_exceeded": _NO_EMITTER,
    "skill.lifecycle.loaded": _NO_EMITTER,
    "skill.lifecycle.completed": _NO_EMITTER,
    "workflow.node.completed": _NO_EMITTER,
    "workflow.completed": _READ_NOT_WRITTEN,
    "agent.execution.started": _NO_EMITTER,
    "agent.execution.failed": _NO_EMITTER,
    "workflow.progress.updated": _NO_EMITTER,
    "workflow.learned": _NO_EMITTER,
    "execution.complete": _NO_EMITTER,
    "execution.tests_executed": _NO_EMITTER,
    "wave.started": _NO_EMITTER,
    "wave.completed": _NO_EMITTER,
    "wave.failed": _NO_EMITTER,
    "wave.task_updated": _NO_EMITTER,
    "research.validated": _NO_EMITTER,
    "research.completed": _NO_EMITTER,
    "research.cache_cleared": _NO_EMITTER,
    "analysis.started": _NO_EMITTER,
    "analysis.discovery_completed": _NO_EMITTER,
    "analysis.research_completed": _NO_EMITTER,
    "analysis.audit_completed": _NO_EMITTER,
    "analysis.bug_analysis_completed": _NO_EMITTER,
    "analysis.synthesis_completed": _NO_EMITTER,
    "analysis.completed": _NO_EMITTER,
    "analysis.failed": _NO_EMITTER,
    "repo.analyzed": _NO_EMITTER,
    "repo.extraction.stored": _NO_EMITTER,
    "guardrail.decision": _NO_EMITTER,
    "system.handoff.created": _NO_EMITTER,
    "risk.score.computed": _NO_EMITTER,
    "audit.violations_cleared": _NO_EMITTER,
    "audit.improvements_cleared": _NO_EMITTER,
    "integration.health.changed": _NO_EMITTER,
    "security.scan.started": _NO_EMITTER,
    "security.scan.failed": _NO_EMITTER,
    "tool.execution.completed": _NO_EMITTER,
    "tool.execution.started": _NO_EMITTER,
    "hook.tool_activity": _NO_EMITTER,
    "security.finding.recorded": _NO_EMITTER,
    "security.finding.detected": _NO_EMITTER,
    "security.scan.completed": _NO_EMITTER,
    "audit.violation_found": _NO_EMITTER,
    "audit.improvement_found": _NO_EMITTER,
    "quality.score.recorded": _NO_EMITTER,
    "system.hook.finding.created": _NO_EMITTER,
    # DEF-75: the eight types whose only writers were functions that only tests called.
    "research.cache_stored": _writer_gone("cache_research", _NOT_READ),
    "skill.executed": _writer_gone("log_skill_execution", _NOT_READ),
    "system.hook.execution.logged": _writer_gone(
        "insert_hook_execution", "the DuckDB hook_executions view and doctor_bypass still read it"
    ),
    "system.approach.captured": _writer_gone(
        "insert_approach, through capture_approach", _NOT_READ
    ),
    "system.project_stats.updated": _writer_gone("update_project_stats", _NOT_READ),
    "system.session.recorded": _writer_gone(
        "insert_session", "the DuckDB sessions view and the workflow-pattern analyzer still read it"
    ),
    "system.session.closed": _writer_gone(
        "end_session", "the DuckDB sessions view and the workflow-pattern analyzer still read it"
    ),
    "system.lesson.captured": _writer_gone("insert_lesson", _NOT_READ),
    # DEF-75: types the reachability-aware guard shows were never produced by shipped code.
    "agent.execution.completed": (
        "no code emits it: the only literals outside the declarations are in the SPARK golden "
        "events and in rust/ds-kernel-spark/src/spark/probe.rs, a #[cfg(test)] module; retire it "
        "with its route and vector (DEF-73)"
    ),
    "execution.started": (
        "core/event_store/legacy_bridge.py returns it only for a legacy activity whose status is "
        "started, pending or in_progress, and its two callers (core/config/state.py) pass status "
        "completed; nothing emits it; retire it with its route and vector (DEF-73)"
    ),
    "execution.failed": (
        "core/event_store/legacy_bridge.py returns it only for a legacy activity whose status is "
        "failed, and its two callers (core/config/state.py) pass status completed; nothing emits "
        "it; retire it with its route and vector (DEF-73)"
    ),
    "finding.recorded": (
        "its only writer, record_finding, was called only by persist_security_findings, which "
        "nothing called; both were deleted by DEF-78, so nothing emits it (the security_events "
        "readers in core/findings still read rows); retire the type with its route and vector "
        "(DEF-73), or give findings a writer"
    ),
    "finding.status_changed": (
        "its only writer, set_finding_status, was called only by finalize_adjudications, which "
        "only tests called; both were deleted by DEF-78, so nothing emits it (the security_events "
        "readers in core/findings still read rows); retire the type with its route and vector "
        "(DEF-73), or give findings a writer"
    ),
    "skill.invoked": (
        "the only dict carrying it is core/eval/runner_process.py's synthetic transcript events, "
        "which an eval scores and nothing writes to the store; the hook emitter that wrote it "
        "was deleted; retire it with its route and vector (DEF-73)"
    ),
}

#: Types a call emits without spelling them in the call: the call takes the name from a table or a
#: function that holds it. Each row names the file and the symbol that holds the type, and why; the
#: test fails when the symbol is gone, no longer holds the type, or is used by nothing reachable, and
#: when the type gains a direct producer (the row is then stale). This is how an intentional dynamic
#: producer is declared. The guard reads a type held in a constant, a local, a default, an enum member,
#: a table or the one value a function returns; it does not read an f-string, nor a function that
#: picks among several types by its arguments. Those are declared here, with the function or table
#: that names the type.
DYNAMIC_EVENT_PRODUCERS = {
    "execution.completed": (
        "core/event_store/legacy_bridge.py",
        "LegacyBridge._map_activity_to_event_type",
        "core/config/state.py (write_pulse) passes activity_type execution.completed with status "
        "completed to LegacyBridge.emit_from_legacy, which names the type with "
        "_map_activity_to_event_type: a function that picks among several types by its arguments, "
        "which the guard does not read",
    ),
}

#: Retired by DEF-61: no producer, no reader. Registering one again is a decision, not an accident.
RETIRED_EVENT_TYPES = (
    "workflow.invocation_recorded",
    "security.finding.logged",
    "security.finding.resolved",
    "decision.recorded",
)


def _event_members() -> dict[str, list[str]]:
    from canonical.events.types_enum import EventType as CanonicalEventType
    from core.events.types import EventType as ConstantEventType

    members: dict[str, list[str]] = {}
    for member in CanonicalEventType:
        members.setdefault(member.value, []).append(member.name)
    for name, value in vars(ConstantEventType).items():
        if name.isupper() and isinstance(value, str):
            members.setdefault(value, []).append(name)
    return members


def _registered_event_types() -> set[str]:
    from config.event_type_registry import all_entries

    return {e.event_type for e in all_entries()}


def _tracked_event_sources() -> dict[str, str]:
    """Every tracked Python and Rust source, and the files that name what runs: pyproject.toml (the
    console scripts) and the workflows, policies, Makefile and hooks that start a module."""
    out: dict[str, str] = {}
    for path in _git_ls("*"):
        if not (path.endswith((".py", ".rs")) or epy._RUNNER_FILE.match(path)):
            continue
        try:
            out[path] = (REPO / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return out


def _event_producer_problems(
    registered: set[str],
    members: dict[str, list[str]],
    files: dict[str, str],
    producerless: dict[str, str],
    retired: tuple[str, ...],
    declared: dict[str, tuple[str, str, str]],
) -> list[str]:
    """Everything wrong with the registry against the source, one sentence each; empty when right."""
    problems = []
    produced = ep.producers(registered, members, files, declared)
    unexplained = sorted(registered - set(produced) - set(producerless))
    if unexplained:
        problems.append(
            f"registered with no producer and no reason: {unexplained}. Add the emit site, or "
            "retire the type from config/event_type_registry_entries_*.py, canonical/events/"
            "types_*.py, rust/ds-events/routes.json, rust/ds-spool/required_keys.json and "
            "kernel/spark/vectors.tsv."
        )
    stale = sorted(t for t in producerless if t in produced or t not in registered)
    if stale:
        problems.append(
            f"named as producerless but now produced or no longer registered: {stale}; remove the row"
        )
    short = sorted(t for t, reason in producerless.items() if ep.says_nothing(reason))
    if short:
        problems.append(f"a producerless row whose reason says nothing: {short}")
    again = sorted(set(retired) & registered)
    if again:
        problems.append(f"a retired event type is registered again: {again}")
    problems += ep.check_declarations(declared, files, registered, members)
    return problems


def test_every_registered_event_type_has_a_producer_or_a_named_reason():
    """Reads the registry and the producers from the real tree. A registered type with no producer
    must be retired (registry, routes, vectors, required keys) or named here with a reason."""
    registered = _registered_event_types()
    assert len(registered) > 100, "the registry read was a stub, not the registry"
    files = _tracked_event_sources()
    assert len(files) > 1000, "the walk reached a stub, not the repository"
    problems = _event_producer_problems(
        registered,
        _event_members(),
        files,
        PRODUCERLESS_EVENT_TYPES,
        RETIRED_EVENT_TYPES,
        DYNAMIC_EVENT_PRODUCERS,
    )
    assert not problems, "\n".join(problems)


def test_a_retired_event_type_leaves_no_route_vector_or_required_key():
    """The Rust route table, the required keys and the SPARK ROUTE vectors are the registry carried
    across; a type retired from the registry must leave all three, and a type added must enter them.
    """
    registered = _registered_event_types()
    routes = json.loads((REPO / "rust/ds-events/routes.json").read_text(encoding="utf-8"))
    required = json.loads((REPO / "rust/ds-spool/required_keys.json").read_text(encoding="utf-8"))
    vectors = {
        ln.split("\t")[1]
        for ln in (REPO / "kernel/spark/vectors.tsv").read_text(encoding="utf-8").splitlines()
        if ln.startswith("ROUTE\t")
    }
    assert set(routes) == registered
    assert vectors == registered
    assert set(required) <= registered


_T = "planted.orphan.type"
_MEMBERS = {_T: ["PLANTED_ORPHAN"]}

#: The planted tree's emitter: a project function that hands its ``event_type`` on to the real sink,
#: which is how every emitter in this repository is built. Nothing else about the name ``emit``
#: matters to the guard: ``write_log`` or ``should_emit`` would not be one.
_EMIT_SRC = (
    "from canonical.events.envelope import CanonicalEventEnvelope\n\n\n"
    "def emit(event_type, **fields):\n"
    "    return CanonicalEventEnvelope(event_type=event_type, session_id=None, payload=fields)\n"
)
_HEAD = (
    "from canonical.events.envelope import CanonicalEventEnvelope\n"
    "from canonical.events.types import EventType\n"
    "from core.emit import emit\n"
    "from spool import writer as _spool\n"
    "from spool.ingestor import _write_to_dual_canonical\n"
)
_RUN = ("core.x",)  # the module the planted tree starts as a program


def _planted(files: dict[str, str], roots: tuple[str, ...] = _RUN) -> list[str]:
    """The planted type's producers over ``files`` (plus the emitter), the module ``core.x`` run."""
    return sorted(
        ep.producers({_T}, _MEMBERS, {"core/emit.py": _EMIT_SRC, **files}, extra_roots=roots)
    )


def _py(body: str | dict[str, str], roots: tuple[str, ...] = _RUN) -> list[str]:
    """``body`` as the text of ``core/x.py`` (head added), or a dict of whole files."""
    files = {"core/x.py": _HEAD + body} if isinstance(body, str) else body
    return _planted(files, roots)


#: Each of these names the type and none of them emits it. Every one defeated the DEF-61 guard, the
#: DEF-75 guard or is the next thing that would: prose, a read, a dispatch table, a test, a document,
#: a writer nothing runs, a call whose name only contains "emit" or "write", code that cannot execute.
_PY_EVENT_MENTIONS = {
    "module docstring": f'"""Emits "{_T}" when done."""\n',
    "function docstring": f'def f():\n    """emits \'{_T}\'"""\n',
    "multi-line docstring": f'def f():\n    """\n    Emits "{_T}".\n    """\n',
    "docstring quoting an insert": (
        f'"""Writes INSERT INTO events (k) VALUES (\'{_T}\')."""\n\n\ndef f():\n    pass\n'
    ),
    "comment line": f'# emit("{_T}")\n',
    "trailing comment": f'x = 1  # emit("{_T}")\n',
    "membership in a tuple": f'if et in ("{_T}",):\n    pass\n',
    "set literal": f'KNOWN = {{"{_T}"}}\n',
    "list assigned to a name": f'TYPES = ["{_T}"]\n',
    "export list": f'__all__ = ["{_T}"]\n',
    "dict key": f'HANDLERS = {{"{_T}": handle}}\n',
    "dict .get": f'h = handlers.get("{_T}")\n',
    "match arm": f'match et:\n    case "{_T}":\n        pass\n',
    "comparison": f'if et == "{_T}":\n    pass\n',
    "sql read, lower case": f"q = \"select * from e where event_type = '{_T}'\"\n",
    "sql read, upper case": f"q = \"SELECT count(*) FROM e WHERE event_type='{_T}'\"\n",
    "log line": f'logger.info("{_T}")\n',
    "a read helper": f'rows = query_events(event_type="{_T}")\n',
    "a status lookup inside an emit": f'emit(status_for("{_T}"))\n',
    "a constructor that is not an event": f'spec = ExpectedEvent(event_type="{_T}")\n',
    "enum member read": "ok = et == EventType.PLANTED_ORPHAN\n",
    "a writer nothing calls": f'def writer():\n    emit("{_T}")\n',
    "a writer only a dead writer calls": (
        f'def inner():\n    emit("{_T}")\n\n\ndef outer():\n    inner()\n'
    ),
    "a writer only its re-export names": (
        f'def writer():\n    emit("{_T}")\n\n\n__all__ = ["writer"]\n'
    ),
    "a writer only imported": (f'from core.y import writer\n\n\ndef writer():\n    emit("{_T}")\n'),
    # A call whose NAME merely contains emit or write is not an event API.
    "write_log": f'write_log("{_T}")\n',
    "a file's write": f'f.write("{_T}")\n',
    "write_text": f'p.write_text("{_T}")\n',
    "should_emit": f'should_emit("{_T}")\n',
    "get_emit_count": f'get_emit_count("{_T}")\n',
    "on_emit": f'bus.on_emit("{_T}", handler)\n',
    "emit of another type, the name in a keyword": f'emit("other.type", note="{_T}")\n',
    "a bus no event API is named for": f'bus.publish("{_T}")\nbus.send("{_T}")\n',
    "a lookalike of the envelope": f'EventEnvelope(event_type="{_T}")\n',
    "a member of something that is not the enum": (
        "from mylib import Status\n\nemit(Status.PLANTED_ORPHAN)\nemit(Status['PLANTED_ORPHAN'])\n"
    ),
    # A library's function whose name contains emit or write is no more an event API of ours.
    "a library's emit": f'from pyee import emit as _e\n\n_e("{_T}")\n',
    "a library's write": f'import os\n\nos.write(1, "{_T}")\n',
    "a library's emitter object": (f'import logbook\n\nlog = logbook.Logger()\nlog.emit("{_T}")\n'),
    "a function that picks among several types": (
        f'def kind(x):\n    if x:\n        return "{_T}"\n    return "other.type"\n\n\n'
        "emit(kind(1))\n"
    ),
    "a dict that is a read filter": f'rows = db.query({{"event_type": "{_T}"}})\n',
    # Code that cannot execute.
    "after a return": f'def go():\n    return\n    emit("{_T}")\n\n\ngo()\n',
    "after a raise": f'def go():\n    raise SystemExit\n    emit("{_T}")\n\n\ngo()\n',
    "in an if False": f'if False:\n    emit("{_T}")\n',
    "in an if 0 inside a function": f'def go():\n    if 0:\n        emit("{_T}")\n\n\ngo()\n',
    "under TYPE_CHECKING": f'if TYPE_CHECKING:\n    emit("{_T}")\n',
    "in an uncalled lambda": f'f = lambda: emit("{_T}")\n',
    "in a lambda nothing holds": f'lambda: emit("{_T}")\n',
    "after a break": f'for i in range(3):\n    break\n    emit("{_T}")\n',
    # Code that nothing starts.
    "a writer named main that nothing calls": f'def main():\n    emit("{_T}")\n',
    "a dunder nothing calls": f'def __getattr__(name):\n    emit("{_T}")\n',
    "a method of a class with a base, never built": (
        f'class A(Base):\n    def handle(self):\n        emit("{_T}")\n'
    ),
    "a decorated function nothing registers": (
        f'import functools\n\n\n@functools.lru_cache\ndef cached():\n    emit("{_T}")\n'
    ),
    "a wrapper decorator from the standard library, then unused": (
        f'import functools\n\n\n@functools.lru_cache(maxsize=1)\ndef cached():\n    emit("{_T}")\n'
    ),
    "a main block of a module only imported": {
        "core/x.py": _HEAD + "import core.y\n",
        "core/y.py": _HEAD + f'if __name__ == "__main__":\n    emit("{_T}")\n',
    },
    "a module nothing imports, top level": {
        "core/x.py": _HEAD,
        "core/orphan.py": _HEAD + f'emit("{_T}")\n',
    },
    "a module nothing imports, if False": {
        "core/x.py": _HEAD,
        "core/orphan.py": _HEAD + f'if False:\n    emit("{_T}")\n',
    },
    "a module nothing imports, main": {
        "core/x.py": _HEAD,
        "core/orphan.py": _HEAD + f'def main():\n    emit("{_T}")\n',
    },
    "a module nothing imports, a route": {
        "core/x.py": _HEAD,
        "core/orphan.py": (
            "from fastapi import FastAPI\n"
            + _HEAD
            + f'app = FastAPI()\n\n\n@app.post("/x")\ndef h():\n    emit("{_T}")\n'
        ),
    },
    "a module nothing imports, a subclass method": {
        "core/x.py": _HEAD,
        "core/orphan.py": _HEAD + f'class A(Base):\n    def handle(self):\n        emit("{_T}")\n',
    },
    "a main block of the package of a run module": {
        "core/__init__.py": _HEAD + f'if __name__ == "__main__":\n    emit("{_T}")\n',
        "core/x.py": _HEAD,
    },
    "a script no workflow runs": {
        "core/x.py": _HEAD,
        "scripts/never.py": _HEAD + f'emit("{_T}")\n',
    },
    "a script a workflow runs, which is a convenience and not a root": {
        "core/x.py": _HEAD,
        "scripts/never.py": _HEAD + f'emit("{_T}")\n',
        ".github/workflows/ci.yml": "run: python scripts/never.py\n",
    },
    "a function the module defines and a variable of the same name": {
        "core/x.py": _HEAD + "import core.zz\nrecord = 3\nrecord\n",
        "core/zz.py": _HEAD + f'def record():\n    emit("{_T}")\n',
    },
}
_PY_EVENT_MENTION_PATHS = {
    "in a tests directory": "tests/unit/test_x.py",
    "in a test_ file outside tests": "core/gates/test_isolation.py",
    "in conftest": "core/conftest.py",
    "in a golden directory": "rust/ds-events/tests/golden/g.py",
    "in docs": "docs/reference/example.py",
    "in the python-removal inventory": "canonical/python-removal/shards/x.py",
    "in a registry declaration": "config/event_type_registry_entries_ai.py",
    "in the enum declaration": "canonical/events/types_enum.py",
    "in the constants declaration": "core/events/types.py",
}
_MAIN = "fn main() { f(); }\n"
_RUST_EVENT_MENTIONS = {
    "line comment": f'// emit_and_tick(env, "{_T}")\nfn f() {{}}\n' + _MAIN,
    "doc comment": f'/// emit_and_tick(env, "{_T}")\nfn f() {{}}\n' + _MAIN,
    "block comment": f'/* emit_and_tick(env, "{_T}") */\nfn f() {{}}\n' + _MAIN,
    "text of another string": f'fn f() {{ let s = "emit_and_tick(env, \\"{_T}\\")"; }}\n' + _MAIN,
    "match arm": f'fn f(t: &str) {{ match t {{ "{_T}" => 1, _ => 0 }}; }}\n' + _MAIN,
    "comparison": f'fn f(t: &str) -> bool {{ t == "{_T}" }}\n' + _MAIN,
    "contains": f'fn f(v: &[&str]) -> bool {{ v.contains(&"{_T}") }}\n' + _MAIN,
    "matches!": f'fn f(t: &str) -> bool {{ matches!(t, "{_T}") }}\n' + _MAIN,
    "array of names": f'const TYPES: &[&str] = &["{_T}"];\n' + _MAIN,
    "a struct literal named like an emitter": (
        f'fn f() {{ let e = emit_args {{ kind: "{_T}" }}; }}\n' + _MAIN
    ),
    "assert": f'fn f(t: &str) {{ assert_eq!(t, "{_T}"); }}\n' + _MAIN,
    "a struct literal that is not an envelope": (
        f'fn f() {{ let q = Filter {{ event_type: "{_T}".into() }}; run(q); }}\n' + _MAIN
    ),
    "cfg(test) module": (
        f'#[cfg(test)]\nmod t {{\n    fn a() {{ emit_and_tick(env, "{_T}"); }}\n}}\n' + _MAIN
    ),
    "cfg(test) module, more attributes": (
        f'#[cfg(test)]\n#[allow(dead_code)]\nmod t {{\n    fn a() {{ emit(env, "{_T}"); }}\n}}\n'
        + _MAIN
    ),
    "cfg(all(test, ..)) module": (
        f'#[cfg(all(test, unix))]\nmod t {{\n    pub fn f() {{ emit_and_tick(env, "{_T}"); }}\n}}\n'
        + _MAIN
    ),
    'cfg(feature = "test-support") module': (
        f'#[cfg(feature = "test-support")]\nmod t {{\n    fn f() {{ emit_and_tick(env, "{_T}"); }}\n}}\n'
        + _MAIN
    ),
    "cfg(any(test, feature)) function": (
        f'#[cfg(any(test, feature = "test-support"))]\nfn f() {{ emit_and_tick(env, "{_T}"); }}\n'
        + "fn main() {}\n"
    ),
    "#[test] function": f'#[test]\nfn a() {{\n    emit_and_tick(env, "{_T}");\n}}\n' + _MAIN,
    # A call whose name only contains emit or write is not an emitter.
    "write_all": f'fn f() {{ out.write_all("{_T}".as_bytes()); }}\n' + _MAIN,
    "emit_filter": f'fn f() {{ emit_filter(env, "{_T}"); }}\n' + _MAIN,
    "write!": f'fn f() {{ write!(out, "{_T}"); }}\n' + _MAIN,
    "a json! literal that is a read": (
        f'fn f() {{ let q = json!({{"event_type": "{_T}"}}); run(q); }}\n' + _MAIN
    ),
    "an emitter name in the wrong position": (
        f'fn f() {{ emit_and_tick(env, name, "{_T}"); }}\n' + _MAIN
    ),
    # Code nothing runs.
    "a private function nothing calls": f'fn f() {{ emit_and_tick(env, "{_T}"); }}\nfn main() {{}}\n',
    "a pub function nothing calls": f'pub fn f() {{ emit_and_tick(env, "{_T}"); }}\nfn main() {{}}\n',
    "a function only a dead function calls": (
        f'fn g() {{ emit_and_tick(env, "{_T}"); }}\nfn f() {{ g(); }}\nfn main() {{}}\n'
    ),
    "a function only a test calls": (
        f'fn g() {{ emit_and_tick(env, "{_T}"); }}\n#[test]\nfn t() {{ g(); }}\nfn main() {{}}\n'
    ),
}
_RUST_EVENT_MENTION_PATHS = {
    "in a tests directory": "rust/ds-x/tests/a.rs",
    "in a benches directory": "rust/ds-x/benches/a.rs",
    "in an examples directory": "rust/ds-x/examples/a.rs",
}
_RUST_EMIT = f'fn f() {{ emit_and_tick(env, "{_T}"); }}\n' + _MAIN


def _rust(files: dict[str, str]) -> list[str]:
    return sorted(ep.producers({_T}, _MEMBERS, files))


def test_a_mention_of_an_event_type_is_not_a_producer_of_it():
    """The type is in the registry and every file below names it; none of them emits it, so the
    guard must still call it producerless. This is the DEF-61 and DEF-75 guards' holes, form by form.
    """
    leaks = []
    for form, body in _PY_EVENT_MENTIONS.items():
        if _py(body):
            leaks.append(f"python: {form}")
    emit = _HEAD + f'emit("{_T}")\n'
    for form, path in _PY_EVENT_MENTION_PATHS.items():
        if _planted({path: emit, "core/x.py": f"import {path[:-3].replace('/', '.')}\n"}):
            leaks.append(f"python: {form}")
    for form, text in _RUST_EVENT_MENTIONS.items():
        if _rust({"rust/ds-x/src/main.rs": text}):
            leaks.append(f"rust: {form}")
    for form, path in _RUST_EVENT_MENTION_PATHS.items():
        if _rust({path: _RUST_EMIT}):
            leaks.append(f"rust: {form}")
    out_of_line = {  # a module only a #[cfg(test)] declaration pulls in is a test file
        "a file only a #[cfg(test)] mod declaration includes": {
            "rust/ds-x/src/main.rs": "#[cfg(test)]\nmod probe;\nfn main() { go(); }\n",
            "rust/ds-x/src/probe.rs": f'pub fn go() {{ emit_and_tick(env, "{_T}"); }}\n',
        },
        "a file of a test module that has a #[path]": {
            "rust/ds-x/src/main.rs": '#[cfg(test)]\n#[path = "elsewhere.rs"]\nmod probe;\nfn main() { go(); }\n',
            "rust/ds-x/src/elsewhere.rs": f'pub fn go() {{ emit_and_tick(env, "{_T}"); }}\n',
        },
        "a dir/mod.rs test module": {
            "rust/ds-x/src/main.rs": "#[cfg(test)]\nmod probe;\nfn main() { go(); }\n",
            "rust/ds-x/src/probe/mod.rs": f'pub fn go() {{ emit_and_tick(env, "{_T}"); }}\n',
        },
        "a submodule of a test module": {
            "rust/ds-x/src/main.rs": "#[cfg(test)]\nmod probe;\nfn main() { go(); }\n",
            "rust/ds-x/src/probe.rs": "mod deep;\n",
            "rust/ds-x/src/probe/deep.rs": f'pub fn go() {{ emit_and_tick(env, "{_T}"); }}\n',
        },
        "a cfg(all(test, ..)) module file": {
            "rust/ds-x/src/main.rs": "#[cfg(all(test, unix))]\nmod probe;\nfn main() { go(); }\n",
            "rust/ds-x/src/probe.rs": f'pub fn go() {{ emit_and_tick(env, "{_T}"); }}\n',
        },
    }
    for form, files in out_of_line.items():
        if _rust(files):
            leaks.append(f"rust: {form}")
    assert not leaks, f"counted as a producer though it only mentions the type: {leaks}"


_COMMON_NAMES = (
    "record run get write log send insert create close handle process update add start stop "
    "apply load build dead emit w"
).split()


@pytest.mark.parametrize("name", _COMMON_NAMES)
def test_a_dead_writer_with_a_common_name_is_not_a_producer(name):
    """The DEF-75 guard reached functions by NAME: a dead ``def record`` was live because some
    reached node mentioned ``record``, a local ``w = 3`` or ``hasattr(o, 'w')`` revived ``def w``.
    Calls are resolved to the function that defines them, so none of these does."""
    dead = {"core/zz_dead.py": _HEAD + f'def {name}():\n    emit("{_T}")\n'}
    mentions = (
        "import core.zz_dead\n"
        f"{name} = 3\n"
        f"hasattr(o, '{name}')\n"
        f"o.{name}()\n"
        f"def local():\n    {name} = 1\n    return {name}\n"
        f"print({name})\n"
        f"getattr(o, '{name}')\n"
    )
    assert _py({"core/x.py": _HEAD + mentions, **dead}) == []
    # ... and the function that IS called, through its module, still counts.
    called = _HEAD + f"import core.zz_dead\n\ncore.zz_dead.{name}()\n"
    assert _py({"core/x.py": called, **dead}) == [_T]
    imported = _HEAD + f"from core.zz_dead import {name} as _w\n\n_w()\n"
    assert _py({"core/x.py": imported, **dead}) == [_T]


#: Each of these emits the type, so the guard must count it. A guard that refuses everything passes
#: the test above; this is the other half.
_PY_EVENT_EMITS = {
    "emit at the top of a module": f'emit("{_T}")\n',
    "a function main calls under the main guard": (
        f'def w():\n    emit("{_T}")\n\n\ndef main():\n    w()\n\n\n'
        'if __name__ == "__main__":\n    main()\n'
    ),
    "a function a route calls": (
        "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n"
        f'@app.post("/x")\ndef h():\n    w()\n\n\ndef w():\n    emit("{_T}")\n'
    ),
    "a registered function": {
        "core/reg.py": "def register(fn):\n    return fn\n",
        "core/x.py": _HEAD
        + f'from core.reg import register\n\n\n@register\ndef h():\n    emit("{_T}")\n',
    },
    "a method called through an attribute": (
        f'class A:\n    def w(self):\n        emit("{_T}")\n\n\nA().w()\n'
    ),
    "a method on an instance a factory returns": (
        f'class A:\n    def w(self):\n        emit("{_T}")\n\n\ndef make():\n    return A()\n\n\n'
        "make().w()\n"
    ),
    "an instance a function stores in a global": (
        f'class A:\n    def w(self):\n        emit("{_T}")\n\n\n_a = None\n\n\ndef init():\n'
        "    global _a\n    _a = A()\n\n\ndef use():\n    _a.w()\n\n\ninit()\nuse()\n"
    ),
    "a method called through self": (
        f"class A:\n    def go(self):\n        self.helper()\n\n    def helper(self):\n"
        f'        emit("{_T}")\n\n\nA().go()\n'
    ),
    "a method through a stored instance": (
        f'class A:\n    def w(self):\n        emit("{_T}")\n\n\nclass B:\n    def __init__(self):\n'
        "        self.a = A()\n\n    def go(self):\n        self.a.w()\n\n\nB().go()\n"
    ),
    "a method called on a parameter of a known class": (
        f'class A:\n    def w(self):\n        emit("{_T}")\n\n\ndef go(a: A):\n    a.w()\n\n\n'
        "go(A())\n"
    ),
    "a method of a subclass the framework calls": (
        "from http.server import BaseHTTPRequestHandler\n\n\n"
        f'class A(BaseHTTPRequestHandler):\n    def do_GET(self):\n        emit("{_T}")\n\n\n'
        "serve(A)\n"
    ),
    "an override reached through the base": (
        f"class Base:\n    def go(self):\n        self.w()\n\n    def w(self):\n        pass\n\n\n"
        f'class Child(Base):\n    def w(self):\n        emit("{_T}")\n\n\nBase().go()\n'
    ),
    "the event_type of an envelope": f'e = CanonicalEventEnvelope(event_type="{_T}")\n',
    "an enum member's value": "emit(EventType.PLANTED_ORPHAN.value)\n",
    "an enum member's value, as a keyword": (
        "CanonicalEventEnvelope(event_type=EventType.PLANTED_ORPHAN.value)\n"
    ),
    "an enum member by subscript": 'emit(EventType["PLANTED_ORPHAN"])\n',
    "an enum member by getattr": 'emit(getattr(EventType, "PLANTED_ORPHAN"))\n',
    "a conditional of types": f'emit("{_T}" if ok else "other.type")\n',
    "a keyword of the emitter": f'emit(event_type="{_T}")\n',
    "a wrapper that passes a parameter on": (
        f"def _emit_event(conn, kind, payload):\n    emit(kind)\n\n\n"
        f'_emit_event(None, "{_T}", {{}})\n'
    ),
    "a wrapper's keyword": (
        f"def _emit_event(conn, kind, payload):\n    emit(kind)\n\n\n"
        f'_emit_event(None, payload={{}}, kind="{_T}")\n'
    ),
    "a wrapper of a wrapper": (
        f"def inner(kind):\n    emit(kind)\n\n\ndef outer(k):\n    inner(k)\n\n\n"
        f'outer("{_T}")\n'
    ),
    "a wrapper that takes the enum": (
        "def _try(event_type, payload):\n    emit(event_type.value)\n\n\n"
        "_try(EventType.PLANTED_ORPHAN, {})\n"
    ),
    "a type held in a constant": f'KIND = "{_T}"\n\n\ndef go():\n    emit(KIND)\n\n\ngo()\n',
    "a type held in a local": f'k = "{_T}"\nemit(k)\n',
    "a type held in a default": f'def go(kind="{_T}"):\n    emit(kind)\n\n\ngo()\n',
    "a type held in an imported constant": {
        "core/consts.py": f'KIND = "{_T}"\n',
        "core/x.py": _HEAD + "from core.consts import KIND\n\nemit(KIND)\n",
    },
    "a type held in a constant of an imported module": {
        "core/consts.py": f'KIND = "{_T}"\n',
        "core/x.py": _HEAD + "import core.consts\n\nemit(core.consts.KIND)\n",
    },
    "a table subscript": f'TABLE = {{"a": "{_T}"}}\nemit(TABLE["a"])\n',
    "a table .get": f'TABLE = {{"a": "{_T}"}}\nemit(TABLE.get("a"))\n',
    "the value a function returns": (f'def kind():\n    return "{_T}"\n\n\nemit(kind())\n'),
    "functools.partial of an emitter": (
        f'import functools\n\nfn = functools.partial(emit, "{_T}")\nfn()\n'
    ),
    "a dict written by the spool writer": (
        f'ev = {{"event_type": "{_T}", "payload": {{}}}}\n_spool.write_event(ev)\n'
    ),
    "a dict held in a name and written": (
        f'ev = {{"event_type": "{_T}", "payload": {{}}}}\n_write_to_dual_canonical(ev)\n'
    ),
    "a dict returned by a builder": (
        f'def build():\n    return {{"event_type": "{_T}"}}\n\n\n_write_to_dual_canonical(build())\n'
    ),
    "a dict(event_type=...) call": f'_write_to_dual_canonical(dict(event_type="{_T}"))\n',
    "a dict key set afterwards": (
        f'ev = {{}}\nev["event_type"] = "{_T}"\n_write_to_dual_canonical(ev)\n'
    ),
    "a dict whose type is a parameter": (
        f'def send_it(kind):\n    _write_to_dual_canonical({{"event_type": kind}})\n\n\n'
        f'send_it("{_T}")\n'
    ),
    "an insert into an events table": (
        f"conn.execute(\"INSERT INTO security_events (event_kind) VALUES ('{_T}')\")\n"
    ),
    "an insert that binds the type with a placeholder": (
        f'conn.execute("INSERT INTO events (event_type) VALUES (?)", ("{_T}",))\n'
    ),
    "an insert that binds a list": (
        f'rows = ["{_T}"]\nconn.executemany("INSERT INTO events (event_type) VALUES (?)", rows)\n'
    ),
    "a function reached through a module attribute": {
        "core/w.py": _HEAD + f'def writer():\n    emit("{_T}")\n',
        "core/x.py": "import core.w\n\ncore.w.writer()\n",
    },
    "a function reached through a from-import of a module": {
        "core/w.py": _HEAD + f'def writer():\n    emit("{_T}")\n',
        "core/x.py": "from core import w\n\nw.writer()\n",
    },
    "a function reached through a renamed module": {
        "core/w.py": _HEAD + f'def writer():\n    emit("{_T}")\n',
        "core/x.py": "import core.w as cw\n\ncw.writer()\n",
    },
    "a function reached through a renamed import": {
        "core/w.py": _HEAD + f'def writer():\n    emit("{_T}")\n',
        "core/x.py": "from core.w import writer as _w\n\n\ndef main():\n    _w()\n\n\nmain()\n",
    },
    "a function reached through a re-export": {
        "core/w.py": _HEAD + f'def writer():\n    emit("{_T}")\n',
        "core/pkg/__init__.py": "from core.w import writer\n",
        "core/x.py": "from core.pkg import writer\n\nwriter()\n",
    },
    "a function reached through a relative import": {
        "core/w.py": _HEAD + f'def writer():\n    emit("{_T}")\n',
        "core/x.py": "from .w import writer\n\nwriter()\n",
    },
    "a function reached through getattr on a module": {
        "core/w.py": _HEAD + f'def writer():\n    emit("{_T}")\n',
        "core/x.py": 'import core.w as m\n\ngetattr(m, "writer")()\n',
    },
    "a function imported inside a function": {
        "core/w.py": _HEAD + f'def writer():\n    emit("{_T}")\n',
        "core/x.py": "def go():\n    from core.w import writer\n\n    writer()\n\n\ngo()\n",
    },
    "a function passed as a value": (
        f'def writer():\n    emit("{_T}")\n\n\nparser.set_defaults(func=writer)\n'
    ),
    "a lambda that is called": f'(lambda: emit("{_T}"))()\n',
    "a lambda that is passed on": f'run_later(lambda: emit("{_T}"))\n',
    "a nested function that is called": (
        f'def go():\n    def inner():\n        emit("{_T}")\n\n    inner()\n\n\ngo()\n'
    ),
    "a module a run module imports": {
        "core/y.py": _HEAD + f'emit("{_T}")\n',
        "core/x.py": "import core.y\n",
    },
    "a module a package init imports": {
        "core/pkg/__init__.py": _HEAD + f'emit("{_T}")\n',
        "core/pkg/m.py": "",
        "core/x.py": "import core.pkg.m\n",
    },
    "a module launched with -m by a run module": {
        "core/y.py": _HEAD + f'if __name__ == "__main__":\n    emit("{_T}")\n',
        "core/x.py": 'import subprocess, sys\n\nsubprocess.run([sys.executable, "-m", "core.y"])\n',
    },
    "a module imported with importlib": {
        "core/y.py": _HEAD + f'emit("{_T}")\n',
        "core/x.py": 'import importlib\n\nimportlib.import_module("core.y")\n',
    },
}
_RUST_EVENT_EMITS = {
    "emit_and_tick": _RUST_EMIT,
    "emit::envelope": f'fn f() {{ let e = emit::envelope(env, "{_T}", json!({{}})); }}\n' + _MAIN,
    "emit_sdlc": f'fn f() {{ emit_sdlc(env, "{_T}", payload, &[], at); }}\n' + _MAIN,
    "token_envelope": f'fn f() {{ token_envelope(env, "{_T}", tok); }}\n' + _MAIN,
    "an Envelope struct literal": (
        f'fn f() {{ let e = Envelope {{ event_type: "{_T}".into(), n: 1 }}; }}\n' + _MAIN
    ),
    "an Envelope struct literal, String::from": (
        f'fn f() {{ let e = CanonicalEnvelope {{ event_type: String::from("{_T}") }}; }}\n' + _MAIN
    ),
    "an event_type pair inside an emitter call": (
        f'fn f() {{ emit_event(env, "other", json!({{"event_type": "{_T}"}})); }}\n' + _MAIN
    ),
    "a function main calls": (
        f'fn g() {{ emit_and_tick(env, "{_T}"); }}\nfn f() {{ g(); }}\n' + _MAIN
    ),
    "a method called through self": (
        f'impl A {{ fn g(&self) {{ emit_and_tick(env, "{_T}"); }}\n'
        "fn f(&self) { self.g(); } }\nfn main() { A.f(); }\n"
    ),
    "a trait method": (
        f'impl Run for A {{ fn go(&self) {{ emit_and_tick(env, "{_T}"); }} }}\nfn main() {{}}\n'
    ),
    "a function carrying an entry attribute": (
        f'#[tokio::main]\nasync fn run() {{ emit_and_tick(env, "{_T}"); }}\n'
    ),
    "a function a const initialiser calls": (
        f'fn g() -> u8 {{ emit_and_tick(env, "{_T}"); 1 }}\nconst X: u8 = g();\nfn main() {{}}\n'
    ),
    "after a cfg(test) module has closed": (
        f'#[cfg(test)]\nmod t {{\n    fn a() {{}}\n}}\n\nfn f() {{ emit_and_tick(env, "{_T}"); }}\n'
        + _MAIN
    ),
    "after an attribute that is not a test": (
        f'#[derive(Clone)]\nstruct S;\n\nfn f() {{ emit_and_tick(env, "{_T}"); }}\n' + _MAIN
    ),
    "a cfg(any(test, unix)) function": (
        f'#[cfg(any(test, unix))]\nfn f() {{ emit_and_tick(env, "{_T}"); }}\n' + _MAIN
    ),
    "a cfg(not(test)) function": (
        f'#[cfg(not(test))]\nfn f() {{ emit_and_tick(env, "{_T}"); }}\n' + _MAIN
    ),
    'a cfg(feature = "other") module': (
        f'#[cfg(feature = "other")]\nmod t {{\n    pub fn f() {{ emit_and_tick(env, "{_T}"); }}\n}}\n'
        "fn main() { t::f(); }\n"
    ),
}


def test_an_emit_is_a_producer_in_every_form_it_takes():
    missed = []
    for form, body in _PY_EVENT_EMITS.items():
        if _py(body) != [_T]:
            missed.append(f"python: {form}")
    for form, text in _RUST_EVENT_EMITS.items():
        if _rust({"rust/ds-x/src/main.rs": text}) != [_T]:
            missed.append(f"rust: {form}")
    # A console script names a function no code calls.
    scripts = {
        "pyproject.toml": '[project.scripts]\nds = "core.x:go"\n',
        "core/x.py": _HEAD + f'def go():\n    emit("{_T}")\n',
    }
    if _planted(scripts, roots=()) != [_T]:
        missed.append("python: a function a console script names")
    scripts["pyproject.toml"] = '[project.scripts]\nds = "core.x:Cli.go"\n'
    scripts["core/x.py"] = _HEAD + f'class Cli:\n    def go(self):\n        emit("{_T}")\n'
    if _planted(scripts, roots=()) != [_T]:
        missed.append("python: a method a console script names")
    # A module a CI workflow, a policy or a git hook starts, by -m or by path.
    for runner in (
        ".github/workflows/ci.yml",
        "canonical/policies/pre-push.yaml",
        "Makefile",
        "hooks/git/pre-push",
    ):
        for command in ("python -m core.x", "py core/x.py"):
            started = {
                "core/x.py": _HEAD + f'if __name__ == "__main__":\n    emit("{_T}")\n',
                runner: f"run: {command}\n",
            }
            if runner.startswith("hooks/"):  # a hook's command, in json
                started["hooks/hooks.json"] = '{"hooks": [{"command": "%s"}]}' % command
            if _planted(started, roots=()) != [_T]:
                missed.append(f"python: a main block run by `{command}` in {runner}")
    # The programs the inventory gate names, present in the tree.
    for module in (*pi.USER_ENTRY_ROOTS, *pi.TOOLING_ENTRY_ROOTS):
        path = module.replace(".", "/") + ".py"
        files = {path: _HEAD + f'if __name__ == "__main__":\n    emit("{_T}")\n'}
        if _planted(files, roots=()) != [_T]:
            missed.append(f"python: the entry program {module}")
    assert not missed, f"emits the type and was not counted: {missed}"


def test_a_producer_says_where_it_is():
    found = ep.producers(
        {_T},
        _MEMBERS,
        {"core/emit.py": _EMIT_SRC, "core/x.py": _HEAD + f'\n\nemit("{_T}")\n'},
        extra_roots=_RUN,
    )
    assert found == {_T: {"core/x.py:8"}}
    found = ep.producers({_T}, _MEMBERS, {"rust/ds-x/src/main.rs": _RUST_EMIT})
    assert found == {_T: {"rust/ds-x/src/main.rs"}}


def test_a_type_stays_a_producer_when_one_of_two_emitters_is_dead():
    """A live emit and a dead one of the same type: the live one is the producer, the dead one is not
    named."""
    files = {
        "core/emit.py": _EMIT_SRC,
        "core/x.py": _HEAD + f'emit("{_T}")\n\n\ndef dead():\n    emit("{_T}")\n',
    }
    assert ep.producers({_T}, _MEMBERS, files, extra_roots=_RUN) == {_T: {"core/x.py:6"}}


_VERDICT_FILES = {"core/emit.py": _EMIT_SRC, "core/x.py": _HEAD + f'emit("{_T}")\n'}


def _verdict(**changes):
    args = {
        "registered": {_T},
        "members": _MEMBERS,
        "files": _VERDICT_FILES,
        "producerless": {},
        "retired": (),
        "declared": {},
    }
    args.update(changes)
    return _event_producer_problems(**args)


def test_the_verdict_names_each_way_the_registry_and_the_source_disagree():
    files = {**_VERDICT_FILES, "pyproject.toml": '[project.scripts]\nds = "core.x:go"\n'}
    assert _verdict(files=files) == []
    reason = "a reason long enough to say something about the type"
    orphan = "planted.second.orphan"

    # A registered type nothing emits, and no row for it.
    unexplained = _verdict(files=files, registered={_T, orphan})
    assert len(unexplained) == 1 and "no producer and no reason" in unexplained[0]
    assert orphan in unexplained[0]
    # ... with the row, it passes.
    assert _verdict(files=files, registered={_T, orphan}, producerless={orphan: reason}) == []

    # A row for a type that is produced (the row is stale), and a row for an unregistered type.
    produced = _verdict(files=files, producerless={_T: reason})
    assert len(produced) == 1 and "now produced" in produced[0]
    unregistered = _verdict(files=files, producerless={orphan: reason})
    assert len(unregistered) == 1 and "no longer registered" in unregistered[0]

    # A row whose reason says nothing.
    empty = _verdict(files=files, registered={_T, orphan}, producerless={orphan: "todo"})
    assert len(empty) == 1 and "says nothing" in empty[0]

    # A retired type that is registered again.
    again = _verdict(files=files, retired=(_T,))
    assert len(again) == 1 and "registered again" in again[0]


def test_a_reason_of_exactly_the_minimum_says_something_and_one_less_says_nothing():
    """The producerless rows and the declared rows share one boundary (they once differed by one)."""
    just_enough = "x" * ep.MIN_REASON
    too_short = "x" * (ep.MIN_REASON - 1)
    assert ep.MIN_REASON == 40
    assert not ep.says_nothing(just_enough) and ep.says_nothing(too_short)
    assert ep.says_nothing(" " * 80), "padding is not a reason"
    files = {**_VERDICT_FILES, "pyproject.toml": '[project.scripts]\nds = "core.x:go"\n'}
    orphan = "planted.second.orphan"
    base = {"files": files, "registered": {_T, orphan}}
    assert _verdict(**base, producerless={orphan: just_enough}) == []
    assert "says nothing" in "".join(_verdict(**base, producerless={orphan: too_short}))


_DECLARED_FILES = {
    "core/emit.py": _EMIT_SRC,
    "core/w.py": _HEAD + 'TABLE = {"in_review": "planted.orphan.type"}\n\n\n'
    'def advance(to):\n    emit(f"{TABLE[to]}")\n\n\n'
    'if __name__ == "__main__":\n    advance("in_review")\n',
    ".github/workflows/ci.yml": "run: python -m core.w\n",
}
_DECLARATION = (
    _T,
    ("core/w.py", "TABLE", "advance emits the name through an f-string; the table spells it"),
)


def test_a_dynamic_producer_is_declared_with_the_symbol_that_holds_the_type():
    """An f-string type has no literal at the sink, so the guard cannot read it: a declaration names
    the table that holds it, and is checked against the code."""
    kwargs = {"files": _DECLARED_FILES, "registered": {_T}, "members": _MEMBERS}
    declared = dict([_DECLARATION])
    # Without the declaration the type is producerless: nothing spells it at an emit call.
    assert "no producer and no reason" in "".join(_verdict(**kwargs))
    assert _verdict(**kwargs, declared=declared) == []

    def broken(**changes):
        path, symbol, reason = _DECLARATION[1]
        row = {"path": path, "symbol": symbol, "reason": reason}
        files = changes.pop("files", None) or _DECLARED_FILES
        row.update(changes)
        return _verdict(
            **{**kwargs, "files": files},
            declared={_T: (row["path"], row["symbol"], row["reason"])},
        )

    assert "has no function or table named GONE" in "".join(broken(symbol="GONE"))
    assert "is not a tracked production file" in "".join(broken(path="core/absent.py"))
    unheld = {
        **_DECLARED_FILES,
        "core/w.py": _DECLARED_FILES["core/w.py"].replace(_T, "other.type"),
    }
    assert "holding" in "".join(broken(files=unheld))
    unused = {
        **_DECLARED_FILES,
        "core/w.py": _DECLARED_FILES["core/w.py"].replace('emit(f"{TABLE[to]}")', "pass"),
    }
    assert "nothing reachable uses TABLE" in "".join(broken(files=unused))
    assert "the reason says nothing" in "".join(broken(reason="because"))
    assert broken(reason="x" * ep.MIN_REASON) == []
    assert "the reason says nothing" in "".join(broken(reason="x" * (ep.MIN_REASON - 1)))
    direct = {**_DECLARED_FILES, "core/d.py": _HEAD + f'emit("{_T}")\n'}
    direct[".github/workflows/ci.yml"] = "run: python -m core.w && python -m core.d\n"
    assert "has a direct producer" in "".join(broken(files=direct))
    assert "is not a tracked production file" in "".join(
        broken(path="docs/w.py", files={"docs/w.py": _DECLARED_FILES["core/w.py"]})
    )


def test_a_declared_type_that_gained_a_rust_producer_is_flagged_stale():
    """The Rust producers are part of "has a direct producer": a type declared for its Python table
    that a Rust emitter now writes literally no longer needs the declaration."""
    files = {**_DECLARED_FILES, "rust/ds-x/src/main.rs": _RUST_EMIT}
    problems = _verdict(
        files=files, registered={_T}, members=_MEMBERS, declared=dict([_DECLARATION])
    )
    assert any("has a direct producer rust/ds-x/src/main.rs" in p for p in problems), problems
    # A Rust emit that nothing runs is not a producer, so the declaration stands.
    dead = {
        **_DECLARED_FILES,
        "rust/ds-x/src/main.rs": f'fn f() {{ emit_and_tick(env, "{_T}"); }}\nfn main() {{}}\n',
    }
    assert (
        _verdict(files=dead, registered={_T}, members=_MEMBERS, declared=dict([_DECLARATION])) == []
    )


def test_a_cfg_test_use_is_not_a_test_module_declaration():
    """A semicolon-terminated test item that is not ``mod x;`` (a ``use``) must not name a file as
    test-only: ``probe.rs`` is a real module here and its emit is a producer."""
    files = {
        "rust/ds-x/src/main.rs": "#[cfg(test)]\nuse crate::probe;\nmod probe;\nfn main() { go(); }\n",
        "rust/ds-x/src/probe.rs": f'pub fn go() {{ emit_and_tick(env, "{_T}"); }}\n',
    }
    assert _rust(files) == [_T]
    declared_test = {
        "rust/ds-x/src/main.rs": "#[cfg(test)]\nmod probe;\nfn main() { go(); }\n",
        "rust/ds-x/src/probe.rs": f'pub fn go() {{ emit_and_tick(env, "{_T}"); }}\n',
    }
    assert _rust(declared_test) == []


def test_a_test_module_file_does_not_hide_a_same_named_file_in_another_directory():
    """The old scan dropped every file whose STEM equalled a test module's stem anywhere in the crate.
    The module a ``mod x;`` names is one path, resolved against the declaring file."""
    files = {
        "rust/ds-x/src/main.rs": "#[cfg(test)]\nmod probe;\nmod other;\nfn main() { go(); }\n",
        "rust/ds-x/src/probe.rs": "pub fn nothing() {}\n",
        "rust/ds-x/src/other/mod.rs": "mod probe;\n",
        "rust/ds-x/src/other/probe.rs": f'pub fn go() {{ emit_and_tick(env, "{_T}"); }}\n',
    }
    assert _rust(files) == [_T]


def test_the_event_apis_the_guard_reads_are_defined_in_the_tree():
    """EVENT_SINKS and EMITTERS_RS name real definitions, with the type where the table says. A
    renamed emitter would otherwise leave a table that matches nothing, and every type it wrote
    would read as producerless (loud) or, worse, a new emitter would be missing from it."""
    files = _tracked_event_sources()
    program = epy.Program(files, set(), {})
    missing = []
    for qualified, sink in epy.EVENT_SINKS.items():
        module = max(
            (m for m in program.mods if qualified.startswith(m + ".")), key=len, default=None
        )
        if module is None:
            missing.append(f"{qualified}: no module")
            continue
        key = f"{module}:{qualified[len(module) + 1:]}"
        node = program.nodes.get(key)
        if node is None:
            missing.append(f"{qualified}: no definition")
        elif node.kind == "function":
            params = node.params[1:] if node.cls else node.params
            ok = (sink.arg is None or (sink.arg < len(params))) and all(
                kw in node.params or kw in {a.arg for a in node.ast_node.args.kwonlyargs}
                for kw in sink.kw
            )
            if not ok:
                missing.append(f"{qualified}: parameters {node.params} do not match {sink}")
        elif node.kind == "class":
            fields = {
                s.target.id
                for s in node.ast_node.body
                if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)
            }
            if not set(sink.kw) <= fields:
                missing.append(f"{qualified}: fields {sorted(fields)} do not match {sink}")
    assert not missing, missing
    for name, position in ep.EMITTERS_RS.items():
        defined = []
        for path, text in files.items():
            if path.endswith(".rs") and ep.is_production(path):
                tokens = ep._rust_without_tests(ep._rust_tokens(text)).tokens
                for i, tok in enumerate(tokens[:-2]):
                    if tok == ("id", "fn") and tokens[i + 1] == ("id", name):
                        params, depth, top = [], 0, []
                        for t in tokens[i + 3 :]:
                            depth += t == ("p", "(")
                            depth -= t == ("p", ")")
                            if depth < 0:
                                break
                            if depth == 0 and t == ("p", ","):
                                params.append(top)
                                top = []
                            elif depth == 0 and t[0] == "id":
                                top.append(t[1])
                        params.append(top)
                        defined.append(params[position][0] if len(params) > position else None)
        assert defined, f"{name} is not a function the Rust tree defines"
        assert set(defined) == {"event_type"}, f"{name}: position {position} holds {defined}"


def test_no_tracked_sql_file_inserts_a_registered_event_type():
    """The guard reads code, and a ``.sql`` file is data: an INSERT of an event type in one would be a
    producer it cannot see (migrations run once, by the migration runner, not as an emit site). None
    does; if one starts to, this fails and the type is declared or the file is read."""
    registered = _registered_event_types()
    found = []
    for path in (p for p in _git_ls("*.sql") if ep.is_production(p)):
        for statement in re.split(r";\s*\n", _read(path)):
            if epy._SQL_INSERT.search(statement):
                found += [(path, t) for t in registered if f"'{t}'" in statement]
    assert not found, found


def test_the_declared_dynamic_producers_name_symbols_the_tree_still_has():
    """The real tree: every declaration holds, with the same check the planted cases break."""
    problems = ep.check_declarations(
        DYNAMIC_EVENT_PRODUCERS,
        _tracked_event_sources(),
        _registered_event_types(),
        _event_members(),
    )
    assert problems == []


# ---------------------------------------------------------------------------------------------------
# DEF-74: no document describes work-order state kept as files that no code writes
# ---------------------------------------------------------------------------------------------------
#
# The authority (SQLite) holds a Work Order's records. A document that says they live in
# `<somewhere>/work-orders/<id>/...` is describing a store only if code writes there. The real
# roots are read from the CODE (the AST of every non-test Python file and the comment-stripped Rust
# source), never from text a comment or docstring can plant.

_DOC_SUFFIXES = (".md", ".mdx", ".rst", ".txt", ".yaml", ".yml", ".mmd")
_POLICY = "docs/contracts/file-structure-authority-policy.md"
_PROJECTION = "docs/architecture/dream-studio-structured-authority-projection-contract.yaml"
_SECURITY_CONTRACT = "docs/contracts/security-review-report-artifact-contract.md"
_SECURITY_DOCS = (
    _SECURITY_CONTRACT,
    "docs/contracts/security-review-tier0-work-order-template.md",
    "docs/contracts/security-review-tier0-work-order.sample.yaml",
)


@functools.cache
def _all_tracked() -> tuple[str, ...]:
    return tuple(_git_ls("*"))


def _tracked(*suffixes: str) -> list[str]:
    return [p for p in _all_tracked() if p.endswith(suffixes)]


def _is_test_or_generated(name: str) -> bool:
    parts = name.split("/")
    return (
        parts[0] == "tests"
        or (parts[0] == "rust" and bool({"tests", "golden", "target"} & set(parts)))
        or parts[:2] == ["canonical", "python-removal"]
    )


def _read(name: str) -> str:
    return (REPO / name).read_text(encoding="utf-8", errors="replace")


def _consts_under(expr: ast.AST) -> set[str]:
    """The strings joined onto a path inside `expr`: the `".planning"` of `cwd / ".planning"`."""
    return {
        n.right.value
        for n in ast.walk(expr)
        if isinstance(n, ast.BinOp)
        and isinstance(n.op, ast.Div)
        and isinstance(n.right, ast.Constant)
        and isinstance(n.right.value, str)
        and n.right.value != "work-orders"
    }


def _names_under(expr: ast.AST) -> set[str]:
    """The variables `expr` is made of: not `Path` of `Path.cwd()` nor `f` of `f(x)`."""
    skipped = set()
    for n in ast.walk(expr):
        if isinstance(n, ast.Attribute):
            skipped.add(id(n.value))
        elif isinstance(n, ast.Call):
            skipped.add(id(n.func))
    return {n.id for n in ast.walk(expr) if isinstance(n, ast.Name) and id(n) not in skipped}


def _py_work_order_roots(sources: dict[str, str]) -> tuple[set[str], set[str]]:
    """(the directories Python code hangs `work-orders/<id>` from, the variables it joins them to).

    A root is read from a path join whose segment is the string `"work-orders"`: the directory is
    the string joined where the variable on the left of that join is defined, as in
    `p_root = planning_root or Path.cwd() / ".planning"`, or in the join's own left operand. A
    comment or a docstring is not code and gives nothing."""
    roots: set[str] = set()
    bases: set[str] = set()
    for text in sources.values():
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        defined: dict[str, set[str]] = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    if isinstance(t, ast.Name):
                        defined.setdefault(t.id, set()).update(_consts_under(node.value))
        for node in ast.walk(tree):
            left: ast.AST | None = None
            if (
                isinstance(node, ast.BinOp)
                and isinstance(node.op, ast.Div)
                and isinstance(node.right, ast.Constant)
                and node.right.value == "work-orders"
            ):
                left = node.left
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("joinpath", "join")
                and any(isinstance(a, ast.Constant) and a.value == "work-orders" for a in node.args)
            ):
                left = node.args[0] if node.func.attr == "join" else node.func.value
            if left is None:
                continue
            names = _names_under(left)
            bases.update(names)
            roots |= _consts_under(left)
            for n in names:
                roots |= defined.get(n, set())
    return roots, bases


_RUST_STRING_OR_COMMENT = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', re.S)


def _rust_work_order_joins(sources: dict[str, str]) -> int:
    """How many `.join("work-orders")` calls the Rust sources make outside comments."""
    total = 0
    for text in sources.values():
        code = _RUST_STRING_OR_COMMENT.sub(
            lambda m: m.group(0) if m.group(0)[0] == '"' else "", text
        )
        total += len(re.findall(r'\.join\(\s*"work-orders"\s*\)', code))
    return total


def _code_work_order_roots() -> tuple[set[str], set[str], int]:
    py = {p: _read(p) for p in _tracked(".py") if not _is_test_or_generated(p)}
    rust = {p: _read(p) for p in _tracked(".rs") if not _is_test_or_generated(p)}
    roots, bases = _py_work_order_roots(py)
    return roots, bases, _rust_work_order_joins(rust)


_SEG = r"[^\s/\\`'\"()\[\]=|,;]+"
_START = r"(?:^|(?<=[\s`'\"()\[\]=|,;]))"
# `<chain>/work-orders` (or `work_orders`), with or without a trailing separator.
_WO_DIR = re.compile(
    _START + rf"(?P<chain>(?:{_SEG}[/\\])*)(?P<name>work[-_]orders)(?P<tail>[/\\]|(?![\w-]|\.\w))",
    re.M,
)
# `<chain>/<work_order_id>/`: a directory per Work Order that is not under `work-orders/`.
_WO_ID_DIR = re.compile(
    _START
    + rf"(?P<chain>(?:{_SEG}[/\\])+)(?P<id><work[-_ ]?order[-_ ]?id>|\{{work[-_]order[-_]id\}})(?=[/\\])",
    re.M,
)
# A line that ends or begins at a path separator continues on the next line.
_PLACEHOLDER = re.compile(r"<[^>]+>|\{[^}]+\}|\$\w+")
_WRAPPED = re.compile(r"([/\\])[ \t]*\n[ \t>#]*|[ \t]*\n[ \t>#]*(?=[/\\])")


def _repo_dirs() -> set[str]:
    dirs: set[str] = set()
    for p in _all_tracked():
        parts = p.split("/")[:-1]
        dirs.update("/".join(parts[: i + 1]) for i in range(len(parts)))
    return dirs


def _stale_work_order_paths(
    docs: dict[str, str], roots: set[str], bases: set[str], repo_dirs: set[str]
) -> list[str]:
    """Every place a document names a Work Order directory that no code writes.

    A chain is real when it is exactly a root the code derives (`.planning`), a placeholder for
    one of the variables the code joins from (`<planning_root>`), such a placeholder in front of a
    root, or a directory the repository itself contains (`core/work_orders`). A chain with a `*`
    is a pattern that matches paths it does not name (a deny-list entry such as
    `**/meta/work-orders/**`), not a store."""
    placeholders = (
        {f"<{b}>" for b in bases} | {f"{{{b}}}" for b in bases} | {f"${b}" for b in bases}
    )
    stale = []
    for name, text in sorted(docs.items()):
        text = _WRAPPED.sub(lambda m: m.group(1) or "", text)
        for m in _WO_DIR.finditer(text):
            chain = m.group("chain").rstrip("/\\")
            if "*" in chain:
                continue
            parts = [p for p in re.split(r"[/\\]", chain) if p and p != "."]
            norm = "/".join(parts)
            wrote = m.group(0)
            after = text[m.end() : m.end() + 1]  # what follows the separator, if any
            if m.group("name") == "work_orders":
                # `core/work_orders` is a package of this repository. A bare `work_orders/<id>`
                # is a directory per Work Order; a bare `work_orders/` is only a word.
                if (norm + "/work_orders").lstrip("/") in repo_dirs:
                    continue
                if not norm and after not in ("<", "{"):
                    continue
                stale.append(f"{name}: {wrote}")
                continue
            if not norm:
                if m.group("tail"):
                    stale.append(f"{name}: {wrote} (no root names where it lives)")
                continue
            ok = (
                norm in roots
                or norm in placeholders
                or (_PLACEHOLDER.fullmatch(parts[0]) and "/".join(parts[1:]) in roots)
                or (norm + "/work-orders") in repo_dirs
            )
            if not ok:
                stale.append(f"{name}: {wrote}")
        for m in _WO_ID_DIR.finditer(text):
            parts = [p for p in re.split(r"[/\\]", m.group("chain")) if p]
            if parts[-1] not in ("work-orders", "work_orders"):
                stale.append(
                    f"{name}: {m.group(0)} (a directory per Work Order outside work-orders/)"
                )
    return stale


def _doc_texts() -> dict[str, str]:
    return {n: _read(n) for n in _tracked(*_DOC_SUFFIXES) if not _is_test_or_generated(n)}


def test_no_document_names_a_work_order_storage_path_no_code_writes():
    roots, bases, rust_joins = _code_work_order_roots()
    # The derivation must see the real store, or it would pass over a tree that names none.
    assert roots == {".planning"}, roots
    assert {"planning_root", "p_root"} <= bases, bases
    assert rust_joins > 0
    # The `.planning/work-orders/<id>/<kind file>` paths of docs/operations/gates.md and
    # docs/reference/gates.md pass because this code still reads and writes them:
    # core.work_orders.artifacts.KIND_TO_FILENAME maps each ceremony kind to its file, and
    # core/work_orders/verify_persist.py writes `planning_root / "work-orders" / id /
    # "review-verdict.json"`. Nothing else under a work-orders directory is named by a document.
    stale = _stale_work_order_paths(_doc_texts(), roots, bases, _repo_dirs())
    assert stale == []


def test_a_planted_stale_work_order_path_is_found_and_a_real_one_is_not():
    roots, bases, _ = _code_work_order_roots()
    dirs = _repo_dirs()
    stale_docs = {
        "docs/a.md": "Evidence: `~/.dream-studio/meta/work-orders/<id>/security/review_report.yaml`.",
        "docs/b.yaml": "refs:\n  - .dream-studio/meta/work-orders/*/approvals/approval.json\n",
        "docs/d.md": "Windows: ~\\.dream-studio\\meta\\work-orders\\<id>\\evidence",
        "docs/e.md": "State is kept under ~/.dream-studio/meta/work-orders and nowhere else.",
        "docs/f.md": "Write to ~/.dream-studio/meta/\nwork-orders/<id>/evidence.",
        "docs/g.yaml": "path: ~/.dream-studio/meta/work-orders/\n",
        "docs/h.md": "Write `<storage_root>/<work_order_id>/security/findings/x.yaml`.",
        "docs/i.md": "Each lives in `~/.dream-studio/state/work_orders/<id>/`.",
        "docs/j.md": "- `work-orders/<id>/` holds the drafts.",
        "docs/k.md": "Under ~/.dream-studio/.planning/work-orders/ (not the project's).",
        "docs/l.md": "{storage_root}/{work_order_id}/evidence",
    }
    for name, text in stale_docs.items():
        found = _stale_work_order_paths({name: text}, roots, bases, dirs)
        assert found and found[0].startswith(name), (name, found)
    real_docs = {
        "docs/m.md": "Gate reads .planning/work-orders/<id>/security-scan.md and `./.planning/work-orders/`.",
        "docs/n.md": "Deny `**/meta/work-orders/**` in a target repo.",
        "docs/o.md": "See core/work_orders/close.py, docs/authoring/work-orders.md and execute-work-orders.",
        "docs/p.md": "`<planning_root>/work-orders/<id>/review-verdict.json` and <repo>/.planning/work-orders/.",
        "docs/q.md": "`.planning/work-orders/{work_order_id}/review-verdict.json`",
        "docs/s.md": "Gate reads .planning/\nwork-orders/<id>/review-verdict.json (wrapped).",
        "docs/r.md": "Run `ds files write --work-order <work_order_id>` for the work orders.",
    }
    for name, text in real_docs.items():
        assert _stale_work_order_paths({name: text}, roots, bases, dirs) == [], name


def test_a_work_order_path_in_a_comment_or_docstring_does_not_make_it_a_root():
    real = {
        "core/a.py": 'def f(planning_root=None):\n    r = planning_root or Path.cwd() / ".planning"\n    return r / "work-orders" / "x"\n'
    }
    fake_comment = {
        "core/b.py": '"""state/work-orders/x lives here."""\n# fake: state/work-orders/x\nX = "state/work-orders/y"\n'
    }
    assert _py_work_order_roots(real)[0] == {".planning"}
    assert _py_work_order_roots(fake_comment) == (set(), set())
    # A real join elsewhere does not turn a variable it never saw into the fake root.
    both = {**real, **fake_comment}
    roots, _ = _py_work_order_roots(both)
    stale = _stale_work_order_paths(
        {"docs/a.md": "kept in state/work-orders/x"}, roots, {"planning_root"}, set()
    )
    assert stale and "state/work-orders" in stale[0]
    # Only a real join of a root counts, and `~/.dream-studio/.planning` is not `.planning`.
    assert _stale_work_order_paths(
        {"docs/a.md": "~/.dream-studio/.planning/work-orders/x"}, roots, {"planning_root"}, set()
    )
    # Rust: a comment's join is not a join.
    assert (
        _rust_work_order_joins(
            {"a.rs": '// root.join("work-orders")\nlet s = "x.join(\\"work-orders\\")";\n'}
        )
        == 0
    )
    assert _rust_work_order_joins({"a.rs": 'let p = root.join("work-orders").join(id);\n'}) == 1


# ---------------------------------------------------------------------------------------------------
# The rewritten documents name only things that exist: tables, artifact kinds, docstore names,
# event types, code references
# ---------------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def authority_schema(tmp_path_factory):
    """(tables, the kinds `business_work_order_artifacts` accepts) from a freshly migrated database."""
    import sqlite3

    from core.config.sqlite_bootstrap import bootstrap_database

    db = tmp_path_factory.mktemp("def74") / "studio.db"
    bootstrap_database(db)
    conn = sqlite3.connect(db)
    try:
        rows = dict(
            conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall()
        )
    finally:
        conn.close()
    check = re.search(r"kind IN \(([^)]*)\)", rows["business_work_order_artifacts"])
    return set(rows), set(re.findall(r"'(\w+)'", check.group(1)))


_TABLE_NAME = re.compile(r"\b((?:business|security)_[a-z_]+)\b")
_BACKTICKED_KINDS = re.compile(r"\bkinds? ((?:`\w+`(?:,? and |, | or )?)+)")
_YAML_KINDS = re.compile(r"\brows of kinds? (\w+(?: and \w+)*)")
_DOCSTORE_NAME = re.compile(r"`(security/[\w/<>-]+\.yaml)`|\bsecurity/[\w/<>-]+\.yaml")
_BACKTICKED_DOTTED = re.compile(r"`([a-z_]+(?:\.[a-z_]+)+)`")
_CODE_REF = re.compile(r"`(core(?:\.\w+)+)`")
_NOT_EVENTS = (".yaml", ".yml", ".json", ".md", ".py", ".db", ".sql", ".rs")


def _unknown_tables(text: str, tables: set[str]) -> list[str]:
    return sorted({t for t in _TABLE_NAME.findall(text) if t not in tables})


def _unknown_kinds(text: str, kinds: set[str]) -> list[str]:
    named: set[str] = set()
    for m in _BACKTICKED_KINDS.finditer(text):
        named.update(re.findall(r"`(\w+)`", m.group(1)))
    for m in _YAML_KINDS.finditer(text):
        named.update(m.group(1).split(" and "))
    return sorted(named - kinds)


def _docstore_names(text: str) -> set[str]:
    return {m.group(0).strip("`") for m in _DOCSTORE_NAME.finditer(text)}


def _unknown_event_types(text: str, events: set[str]) -> list[str]:
    families = {e.split(".")[0] for e in events}
    return sorted(
        {
            t
            for t in _BACKTICKED_DOTTED.findall(text)
            if t.split(".")[0] in families and not t.endswith(_NOT_EVENTS) and t not in events
        }
    )


def _unresolved_code_refs(text: str) -> list[str]:
    """A backticked `core.pkg.module.NAME` must be a file of the repository that names NAME."""
    missing = []
    for ref in sorted(set(_CODE_REF.findall(text))):
        parts = ref.split(".")
        for i in range(len(parts), 1, -1):
            module = Path(*parts[:i]).with_suffix(".py")
            if (REPO / module).is_file():
                if i < len(parts) and not re.search(
                    rf"\b{re.escape(parts[i])}\b", _read(module.as_posix())
                ):
                    missing.append(ref)
                break
        else:
            missing.append(ref)
    return missing


def _authority_model_docs() -> dict[str, str]:
    return {p: _read(p) for p in (_POLICY, _PROJECTION)}


def test_the_authority_model_docs_name_only_tables_that_exist(authority_schema):
    tables, _ = authority_schema
    assert "business_work_order_artifacts" in tables and "security_events" in tables
    for name, text in _authority_model_docs().items():
        assert _unknown_tables(text, tables) == [], name
    assert _unknown_tables("rows of `business_work_order_files`", tables) == [
        "business_work_order_files"
    ]
    assert _unknown_tables("the `security_event` spine", tables) == ["security_event"]


def test_the_authority_model_docs_name_only_artifact_kinds_the_authority_accepts(authority_schema):
    _, kinds = authority_schema
    assert {"operator_decision", "decision_request", "report", "eval"} <= kinds
    for name, text in _authority_model_docs().items():
        assert _unknown_kinds(text, kinds) == [], name
    # Both the policy's backticked phrasing and the projection contract's bare one are read.
    assert _unknown_kinds("kind `reportx`", kinds) == ["reportx"]
    assert _unknown_kinds("kinds `report` and `evalx`", kinds) == ["evalx"]
    assert _unknown_kinds("kinds `report`, `eval`, and `escalationz`", kinds) == ["escalationz"]
    assert _unknown_kinds("  - rows of kind report and evalx\n", kinds) == ["evalx"]
    assert _unknown_kinds("rows of kind operator_decision", kinds) == []
    # The projection contract names kinds in this phrasing at all: the reader must see them.
    assert _YAML_KINDS.search(_read(_PROJECTION))


def test_the_security_docstore_names_are_the_same_in_every_document(authority_schema):
    contract = _docstore_names(_read(_SECURITY_CONTRACT))
    assert len(contract) == 4, contract
    policy = _docstore_names(_read(_POLICY))
    assert policy == contract, policy ^ contract
    for name in _SECURITY_DOCS:
        assert _docstore_names(_read(name)) <= contract, name
    # A name changed in one of two mentions is a different name.
    changed = _read(_POLICY).replace(
        "`security/release_gate.yaml`", "`security/release_gates.yaml`", 1
    )
    assert _docstore_names(changed) != contract


def test_the_authority_model_docs_name_only_event_types_and_code_that_exist():
    from canonical.events.types_enum import EventType

    events = {e.value for e in EventType}
    assert "finding.recorded" in events
    for name, text in _authority_model_docs().items():
        assert _unknown_event_types(text, events) == [], name
        assert _unresolved_code_refs(text) == [], name
    assert _unknown_event_types("a `finding.created` event", events) == ["finding.created"]
    assert _unknown_event_types("the `files.db` store and `core.work_orders`", events) == []
    assert _unresolved_code_refs("`core.work_orders.artifacts.VALID_KINDS`") == []
    assert _unresolved_code_refs("`core.work_orders.artifacts.VALID_KIND`") == [
        "core.work_orders.artifacts.VALID_KIND"
    ]
    assert _unresolved_code_refs("`core.work_orders.artifacts.NO_SUCH_NAME`") == [
        "core.work_orders.artifacts.NO_SUCH_NAME"
    ]
    assert _unresolved_code_refs("`core.work_orders.no_such_module.X`") == [
        "core.work_orders.no_such_module.X"
    ]


def test_the_policy_places_work_order_records_in_the_authority():
    policy = _read(_POLICY)
    for required in (
        "## Work Order Records",
        "`business_work_orders`",
        "`business_tasks`",
        "`business_work_order_artifacts`",
        "`finding.recorded`",
        "`ds files write --work-order <work-order-id>`",
        "non-authority",
        "no directory of per-Work-Order files is canonical",
    ):
        assert required in policy, required
    for removed in (
        "approval.json",
        "operator_decision.json",
        "request.json",
        "mutation_validation_evidence",
        "security/findings/",
        "meta/work-orders",
        "`approvals/`",
        "`projections/`",
        "`evals/`",
    ):
        assert removed not in policy, removed


def test_the_policy_names_the_repo_and_meta_locations_and_its_guardrails():
    policy = _read(_POLICY)
    for required in (
        "## Canonical Repo-Owned Locations",
        "`docs/contracts/`",
        "`docs/operations/`",
        "`docs/architecture/`",
        "`core/`",
        "`interfaces/`",
        "`tests/`",
        "`schemas/`",
        "## Generated Local Meta Locations",
        "`~/.dream-studio/meta/audit/`",
        "Generic public docs should use portable paths.",
        "## Generated-Vs-Canonical Authority Rules",
        "## Duplicate Contract Location Rules",
        "## Target-Repo Artifact Leakage Rules",
        "A generated artifact in a canonical source location does not become canonical by placement alone.",
        "Do not create parallel contract trees.",
        "must not leak target repository artifacts",
        "Is this artifact canonical source or generated projection?",
        "Does the artifact use the correct format?",
        "Does the artifact live in the correct location?",
        "Is the artifact allowed to be committed?",
        "Is this repo-owned, local-meta-owned, target-repo-owned, or generated?",
        "Does this create a duplicate authority path?",
        "Does this leak target-repo artifacts into Dream Studio?",
        "Does this require schema validation now or later?",
        "Are forbidden paths excluded?",
    ):
        assert required in policy, required
    for ref in (
        "docs/contracts/artifact-format-policy.md",
        _SECURITY_CONTRACT,
    ):
        assert ref in policy
        assert (REPO / ref).is_file()


#: Modules that already keep a ``logger`` nothing in them uses. The set only shrinks: a module
#: that stops being listed here because its logger is gone or used fails the second assertion
#: until the entry is removed, and a new one fails the first.
_UNUSED_LOGGER_ALREADY = frozenset(
    {
        "core/eval/matcher.py",
        "core/expansion/disambiguation.py",
        "core/projections/framework_shared.py",
    }
)


def unused_loggers(source: str) -> list[str]:
    """Module-level ``name = logging.getLogger(...)`` whose name nothing in the module reads."""
    tree = ast.parse(source)
    made = {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and ast.unparse(node.value.func) in ("logging.getLogger", "getLogger")
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    read = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    return sorted(made - read)


def test_a_logger_nothing_reads_is_found():
    """DEF-78 left ``import logging`` and ``logger`` in core/findings/model.py after the only code
    that logged was removed. flake8 cannot see it (the assignment uses the import), so a module
    that keeps a logger it never reads is dead code that only this check finds."""
    dead = "import logging\nlogger = logging.getLogger(__name__)\n\ndef f():\n    return 1\n"
    used = dead.replace("return 1", "logger.info('x')")
    from_import = "from logging import getLogger\nlog = getLogger(__name__)\n"
    assert unused_loggers(dead) == ["logger"]
    assert unused_loggers(used) == []
    assert unused_loggers(from_import) == ["log"]


def test_no_shipped_module_keeps_a_logger_it_never_reads():
    found = set()
    for path in _git_ls("*.py"):
        if path.startswith(("tests/", "canonical/python-removal/")) or "/tests/" in path:
            continue
        try:
            source = (REPO / path).read_text(encoding="utf-8", errors="replace")
            if unused_loggers(source):
                found.add(path)
        except (SyntaxError, ValueError, OSError):
            continue
    assert (
        found <= _UNUSED_LOGGER_ALREADY
    ), f"a module keeps a logger it never reads: {sorted(found - _UNUSED_LOGGER_ALREADY)}"
    assert (
        found >= _UNUSED_LOGGER_ALREADY
    ), f"remove from _UNUSED_LOGGER_ALREADY: {sorted(_UNUSED_LOGGER_ALREADY - found)}"
