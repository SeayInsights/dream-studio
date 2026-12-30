"""Every remaining piece of Python, classified, with what replaces it (work order PYRM-0).

Operator direction 2026-12-29: all remaining Python is removed, whatever is decided about the SPARK
core (``docs/architecture/kernel-language-split.md``). This module is the inventory that the removal
plan (``docs/architecture/python-removal-plan.md``) is written from. It is generated from the
checkout, never typed: ``canonical/python-removal/inventory.json`` is what ``--write`` produces, and
``tests/unit/test_python_inventory.py`` regenerates it and compares. A Python file that no rule below
places makes the check fail, so Python cannot grow somewhere nobody classified.

WHAT IS INVENTORIED (``python_bearing``). A tracked file is Python-bearing when it is

* ``python``: a ``.py`` or ``.pyi`` file, or any file whose first line is a ``#!`` naming a Python
  interpreter;
* ``embedded-python``: a file of an executable kind (workflow, policy manifest, shell, PowerShell or
  batch script, Makefile, Dockerfile, pre-commit config, packaging and dependency manifest, MCP or
  editor task config, Jinja template) that names a Python interpreter (``python``, ``python3``,
  ``py``, ``DS_PYTHON``, ``setup-python``, ``pip install``). Prose (``*.md``) is not an executable kind
  and is not inventoried: a document that mentions ``py -m`` runs nothing;
* ``rust-spawns-python``: a ``.rs`` file that reads ``DS_PYTHON`` or starts a Python interpreter, outside
  comments. These are the places where deleting Python changes Rust code.

CLASSES (``_scan_python`` and ``classify_embedded``; the first rule that matches decides, and no match
is ``unclassified``):

* ``test``: a path under ``tests/``, and any non-Python test-driver file there.
* ``shipped``: reaches a user. A Python file that the wheel packages (``pyproject.toml``
  ``[tool.setuptools]`` packages and ``py-modules``, ``[tool.dream-studio]`` ``shipped-root-data``) is
  ``shipped`` when it is reachable by static imports (``ast``; imports inside functions and
  ``importlib.import_module`` with a literal included) from a user entry point: the console script of
  ``pyproject.toml`` plus ``USER_ENTRY_ROOTS`` (the daemons and servers that are started as programs).
  A data file under shipped-root-data, the launchers ``ds.cmd`` ``ds.ps1`` ``install.*`` and the
  dependency manifests of the shipped application are ``shipped`` too.
* ``tooling``: build, CI or contributor tooling. A packaged file that no user entry reaches but a CI,
  gate or script command names (``-m module`` or a ``.py`` path) or a tooling file imports; the Python
  under ``scripts/``, ``kernel/`` and ``rust/*/tools/`` (the golden recorders); ``setup.py``; and the
  workflow, manifest, Docker and script files that run Python.
* A packaged Python file reached by neither is ``shipped`` with ``reach: unreferenced``: it ships in
  the wheel and nothing runs it. These are deletions, not ports (see the plan).

Each row also carries its ``surface`` (``SURFACES``: the first glob that matches), its ``owner`` (the
package directory, or for a test the directory of the test), the Rust crates whose "Python reference"
column in ``rust/README.md`` names it (``rust``), the golden recorders under ``rust/*/tools`` that
import it (``oracle``), and for a Python test its ``subject`` and ``disposition``.

TEST DISPOSITION (``disposition``; the first rule that matches decides):

1. ``freeze``: the test drives the Rust port or the golden machinery beside Python (it names
   ``ds-rs``, ``DS_RS_BIN``, ``ds_route``, ``DS_GOLDEN`` or ``regen-golden``). Its scenarios are the
   oracle: they are recorded as golden fixtures before the Python they run is deleted.
2. ``retire``: a support file of the Python suite (``conftest.py``, ``__init__.py``, helpers,
   factories, fixture modules): it goes with the last Python test.
3. ``retire``: the subject is ``tooling`` (a gate, a CI script, a recorder). The test goes with the
   tool; a tool that is kept is re-specified in Rust by its own work order with its own tests.
4. ``freeze``: the subject has a Rust counterpart (``rust`` or ``oracle`` is not empty). Python is the
   reference the port was proved against; its scenarios are frozen as fixtures, not rewritten.
5. ``port``: the subject is shipped and has no Rust counterpart yet: the behaviour has to exist
   after the removal, so the test is rewritten in Rust with the port.
6. ``port``: no subject was found (the test imports nothing the inventory knows). It is presumed to
   guard behaviour that survives until a reviewer shows otherwise.

The subject of a test is the inventoried module it imports whose name best matches the test file's
name (the module's file name contained in the test's name scores 2, any other import scores 1), then
the module imported most often, then the path.

Usage::

    python -m core.gates.python_inventory            # check the committed inventory; exit 1 if stale
    python -m core.gates.python_inventory --write    # rewrite inventory.json and the plan's tables
    python -m core.gates.python_inventory --print    # print the headline figures
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import functools
import json
import re
import subprocess
import sys
import tomllib
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

REPO_ROOT = Path(__file__).resolve().parents[2]

INVENTORY = "canonical/python-removal/inventory.json"
PLAN = "docs/architecture/python-removal-plan.md"
SCHEMA = 1

#: Programs started as programs, not imported by the console script. A root is a module that a user
#: or the operating system starts: the daemon, the servers, the hook emitter. Each is checked to
#: exist, so a rename cannot leave a root that reaches nothing.
USER_ENTRY_ROOTS: dict[str, str] = {
    "interfaces.cli.ds": "the `ds` command tree, started by the launchers and `python -m`",
    "interfaces.cli.ds_entry": "the global entry point script",
    "spool.ingestor": "the spool ingestor daemon",
    "integrations.mcp.app": "the MCP server (`ds mcp serve`)",
    "integrations.run_api.app": "the run API server",
    "emitters.claude_code.run": "the Claude Code hook emitter, run as a program by a hook",
}

#: Files whose Python mentions are about the shipped application and its users, not the contributor.
#: Programs that CI or a git hook starts and that no command line in the repository names.
TOOLING_ENTRY_ROOTS: dict[str, str] = {
    "core.gates.pre_push": "the pre-push gate runner, started by the git hook and by `python -m`",
}

USER_LAUNCHERS = (
    "ds.cmd",
    "ds.ps1",
    "install.ps1",
    "install.sh",
    "interfaces/cli/statusline-command.sh",
)
USER_MANIFESTS = (
    "requirements.txt",
    "requirements.lock",
    "requirements-semantic.txt",
    "pyproject.toml",
)

#: Script kinds name an interpreter in prose-free code: any mention outside a comment counts.
_SCRIPT_SUFFIXES = {".sh", ".ps1", ".cmd", ".bat"}
_SCRIPT_NAMES = {"Makefile"}
_SCRIPT_GLOBS = ("Dockerfile*", "*/Dockerfile*", "*.runtime-check", "*.provider", "*.egress")
#: Data kinds (workflows, manifests, templates, editor and MCP config) carry a lot of prose and code
#: samples; only a command, a ``command: [py, ...]`` list, ``setup-python``, ``pip install`` or
#: ``FROM python`` counts.
_DATA_SUFFIXES = {".yml", ".yaml", ".toml", ".j2", ".json"}
#: Files that are Python packaging or tooling configuration whatever they contain.
_PYTHON_CONFIG = re.compile(
    r"(^|/)(requirements[\w.-]*\.(txt|lock)|pyproject\.toml|pyrightconfig\.json|\.flake8|setup\.cfg)$"
)
#: The directories that hold data the inventory is not about (recorded answers, not code).
_DATA_DIRS = ("/golden/", "rust/target/")

_INTERPRETER = re.compile(
    r"(?<![\w./-])(?:python3?(?:\.\d+)?|py)(?:\.exe)?(?![\w.-])"
    r"|\bDS_PYTHON\b|\bsetup-python\b|\bpip(?:3)? install\b",
    re.IGNORECASE,
)
_EXEC_FORM = re.compile(
    r"(?<![\w./-])(?:python3?(?:\.\d+)?|py)(?:\.exe)?\s+(?:-[0-9.]+\s+)?(?:-[mcIuB]\b|[\w./\\-]+\.py\b)"
    r"|\[\s*[\"']?(?:py|python3?)[\"']?\s*,|\bDS_PYTHON\b|\bsetup-python\b|\bpip(?:3)? install\b"
    r"|^\s*FROM\s+python\b|\"command\"\s*:\s*\"(?:py|python3?)\"",
    re.IGNORECASE | re.MULTILINE,
)
_SHEBANG = re.compile(r"^#!.*\bpython", re.IGNORECASE)
_TARGET_MODULE = re.compile(r"(?<![\w-])-m[\s,]+[\"']?([A-Za-z_][\w.]*)")
_TARGET_SCRIPT = re.compile(r"(?<![\w.])((?:[\w.-]+[/\\])*[\w.-]+\.py)\b")
_RUST_SPAWN = re.compile(
    r'DS_PYTHON|Command::new\(\s*"(?:py|python3?)(?:\.exe)?"|(?<!=> )"python3?"'
)
_FREEZE_MARKERS = re.compile(r"ds-rs|DS_RS_BIN|ds_route|DS_GOLDEN|regen-golden")


# ---------------------------------------------------------------------------------------------------
# What is tracked
# ---------------------------------------------------------------------------------------------------


def _ls_files(repo_root: Path, *flags: str) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z", *flags], cwd=repo_root, capture_output=True, check=True
    ).stdout
    return [p for p in out.decode("utf-8").split("\0") if p]


def tracked_files(repo_root: Path) -> list[str]:
    """``git ls-files`` of ``repo_root``, sorted, once each, POSIX separators. An unmerged path is
    listed once per stage (1, 2, 3), so the list is a set: a path is one row, never three."""
    return sorted(set(_ls_files(repo_root)))


class UnmergedIndex(RuntimeError):
    """The index holds a merge in progress; the inventory is computed from the index."""


def unmerged_paths(repo_root: Path) -> list[str]:
    """The paths a merge has left unresolved (``git ls-files -u``)."""
    return sorted({line.partition("\t")[2] for line in _ls_files(repo_root, "-u")})


def refuse_unmerged(repo_root: Path) -> None:
    """Raise ``UnmergedIndex`` while any path is unmerged. Run during a conflicted merge, ``--write``
    once wrote the conflicted file's row three times (15 embedded-python files, 2397 lines, for 13 and
    1731) and the committed inventory then differed from a clean index."""
    unmerged = unmerged_paths(repo_root)
    if unmerged:
        raise UnmergedIndex(
            "resolve the merge first; the inventory is computed from the index and "
            f"{len(unmerged)} path(s) are unmerged: {', '.join(unmerged[:5])}"
            + (" ..." if len(unmerged) > 5 else "")
        )


def _read(repo_root: Path, rel: str, overlay: dict[str, str] | None) -> str | None:
    if overlay is not None and rel in overlay:
        return overlay[rel]
    try:
        return (repo_root / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _is_data(path: str) -> bool:
    return any(d in "/" + path if d.startswith("/") else path.startswith(d) for d in _DATA_DIRS)


def _kind_of(path: str) -> str:
    """``script``, ``data`` or ``other`` (never inventoried unless it is Python configuration)."""
    p = PurePosixPath(path)
    if _PYTHON_CONFIG.search(path):
        return "config"
    if p.suffix in _SCRIPT_SUFFIXES or p.name in _SCRIPT_NAMES:
        return "script"
    if any(fnmatch.fnmatchcase(path, g) for g in _SCRIPT_GLOBS):
        return "script"
    if p.suffix in _DATA_SUFFIXES or p.name == ".pre-commit-config.yaml":
        return "data"
    return "other"


def _code_lines(path: str, text: str) -> list[str]:
    """The lines of ``text`` that are not whole-line comments of the file's language."""
    suffix = PurePosixPath(path).suffix
    if suffix in (".rs",):
        marks: tuple[str, ...] = ("//",)
    elif suffix in (".cmd", ".bat"):
        marks = ("rem ", "REM ", "::")
    elif suffix == ".json":
        marks = ("//",)
    else:
        marks = ("#",)
    return [ln for ln in text.splitlines() if not ln.lstrip().startswith(marks)]


#: Files that name Python in order to describe or register it, and run nothing.
NOT_EXECUTED = {
    "canonical/rules.yml": "a register of rules and the tests that enforce them",
    INVENTORY: "this inventory, which quotes the commands it found",
}

#: Manifests whose named files another test already resolves (``test_gate_manifests_name_real_files``).
TARGETS_CHECKED_ELSEWHERE = ("canonical/policies/", ".github/workflows/")


def python_bearing(path: str, text: str | None) -> str | None:
    """``python``, ``python-config``, ``embedded-python``, ``rust-spawns-python`` or None."""
    if _is_data(path) or path in NOT_EXECUTED:
        return None
    if path.endswith((".py", ".pyi")):
        return "python"
    kind = _kind_of(path)
    if kind == "config":
        return "python-config"
    if text is None:
        return None
    if _SHEBANG.match(text.split("\n", 1)[0]):
        return "python"
    if path.endswith(".rs"):
        return (
            "rust-spawns-python"
            if any(_RUST_SPAWN.search(ln) for ln in _code_lines(path, text))
            else None
        )
    code = "\n".join(_code_lines(path, text))
    if kind == "script" and _INTERPRETER.search(code):
        return "embedded-python"
    if kind == "data" and _EXEC_FORM.search(code):
        return "embedded-python"
    return None


def embedded_targets(text: str) -> list[str]:
    """Modules (``-m x``) and scripts (``x.py``) a non-Python file runs, sorted. The test files a
    manifest hands to pytest are not targets (they would change the inventory every time one is
    enrolled), and neither is the ``pytest`` module itself."""
    found = {m.group(1) for m in _TARGET_MODULE.finditer(text)}
    found |= {m.group(1).replace("\\", "/") for m in _TARGET_SCRIPT.finditer(text)}
    return sorted(t for t in found if t != "pytest" and not t.startswith("tests/"))


# ---------------------------------------------------------------------------------------------------
# Packaging: what the wheel ships
# ---------------------------------------------------------------------------------------------------


class Packaging:
    """The wheel's contents as ``pyproject.toml`` declares them."""

    def __init__(self, repo_root: Path, overlay: dict[str, str] | None = None) -> None:
        text = _read(repo_root, "pyproject.toml", overlay) or ""
        data = tomllib.loads(text) if text else {}
        st = data.get("tool", {}).get("setuptools", {})
        find = st.get("packages", {}).get("find", {})
        self.include: list[str] = find.get("include", [])
        self.exclude: list[str] = find.get("exclude", [])
        self.py_modules: list[str] = st.get("py-modules", [])
        self.root_data: list[str] = (
            data.get("tool", {}).get("dream-studio", {}).get("shipped-root-data", [])
        )
        self.scripts: dict[str, str] = data.get("project", {}).get("scripts", {})

    def package_of(self, path: str) -> str:
        parent = PurePosixPath(path).parent
        return "" if str(parent) == "." else ".".join(parent.parts)

    def packaged(self, path: str) -> bool:
        """A ``.py`` path the wheel carries as a module."""
        if path.removesuffix(".py") in self.py_modules and "/" not in path:
            return True
        pkg = self.package_of(path)
        if not pkg:
            return False
        if any(fnmatch.fnmatchcase(pkg, e) for e in self.exclude):
            return False
        return any(fnmatch.fnmatchcase(pkg, i) for i in self.include)

    def root_data_file(self, path: str) -> bool:
        """A file shipped as root data (``templates/**/*``): carried verbatim, run by a skill."""
        for pat in self.root_data:
            rx = (
                re.escape(pat)
                .replace(r"\*\*/", "(?:.*/)?")
                .replace(r"\*\*", ".*")
                .replace(r"\*", "[^/]*")
            )
            if re.fullmatch(rx, path):
                return True
        return False

    def console_roots(self) -> list[str]:
        return sorted(v.split(":")[0] for v in self.scripts.values())


# ---------------------------------------------------------------------------------------------------
# Import graph
# ---------------------------------------------------------------------------------------------------


def module_name(path: str) -> str:
    m = path.removesuffix(".py").replace("/", ".")
    return m.removesuffix(".__init__")


class Facts(NamedTuple):
    """What the inventory reads out of one Python file, parsed once."""

    imports: frozenset[str]
    strings: frozenset[str]
    test_functions: int


def _imported_names(tree: ast.AST, module: str, is_pkg: bool) -> set[str]:
    """Dotted names a module imports, anywhere in it (including inside functions)."""
    pkg = module if is_pkg else module.rpartition(".")[0]
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out.update(a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom):
            if n.level:
                base = pkg.split(".") if pkg else []
                base = base[: max(len(base) - (n.level - 1), 0)]
                b = ".".join(base + ([n.module] if n.module else []))
            else:
                b = n.module or ""
            if b:
                out.add(b)
                out.update(f"{b}.{a.name}" for a in n.names)
        elif isinstance(n, ast.Call):
            fn = n.func
            name = getattr(fn, "attr", getattr(fn, "id", ""))
            if (
                name in ("import_module", "__import__")
                and n.args
                and isinstance(n.args[0], ast.Constant)
                and isinstance(n.args[0].value, str)
            ):
                out.add(n.args[0].value)
    return out


@functools.lru_cache(maxsize=None)
def file_facts(src: str, module: str, is_pkg: bool) -> Facts:
    """Imports, string constants and test-function count of ``src`` (empty when it does not parse).
    Cached on the text, so a second run over an unchanged tree parses nothing."""
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError):
        return Facts(frozenset(), frozenset(), 0)
    strings = {
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and len(n.value) < 300
    }
    tests = sum(
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")
        for n in ast.walk(tree)
    )
    return Facts(frozenset(_imported_names(tree, module, is_pkg)), frozenset(strings), tests)


class Graph:
    """Static import graph over the modules a name map knows."""

    def __init__(self, modules: dict[str, str], facts: dict[str, Facts]) -> None:
        self.modules = modules  # dotted module -> path
        self.edges: dict[str, set[str]] = {}
        self.longest: dict[str, set[str]] = {}
        for mod, path in modules.items():
            names = facts[path].imports if path in facts else frozenset()
            self.edges[mod] = {m for n in names for m in self._prefixes(n)}
            self.longest[mod] = {m for m in (self._leaf(n) for n in names) if m}

    def _prefixes(self, name: str) -> list[str]:
        parts = name.split(".")
        return [
            ".".join(parts[:i])
            for i in range(1, len(parts) + 1)
            if ".".join(parts[:i]) in self.modules
        ]

    def _leaf(self, name: str) -> str | None:
        found = self._prefixes(name)
        return found[-1] if found else None

    def leaf(self, name: str) -> str | None:
        return self._leaf(name)

    def reach(self, roots: list[str]) -> set[str]:
        seen: set[str] = set()
        stack = [r for r in roots if r in self.modules]
        while stack:
            x = stack.pop()
            if x in seen:
                continue
            seen.add(x)
            parent = x.rpartition(".")[0]
            if parent in self.modules:
                stack.append(parent)
            stack.extend(self.edges.get(x, ()))
        return seen


# ---------------------------------------------------------------------------------------------------
# Rust side: which crate names which Python file, which recorder imports it
# ---------------------------------------------------------------------------------------------------


def _expand_braces(token: str) -> list[str]:
    m = re.search(r"\{([^{}]+)\}", token)
    if not m:
        return [token]
    return [
        r
        for alt in m.group(1).split(",")
        for r in _expand_braces(token[: m.start()] + alt.strip() + token[m.end() :])
    ]


def workspace_crates(repo_root: Path, overlay: dict[str, str] | None = None) -> set[str]:
    text = _read(repo_root, "rust/Cargo.toml", overlay)
    if not text:
        return set()
    members = tomllib.loads(text).get("workspace", {}).get("members", [])
    return {PurePosixPath(m).name for m in members}


def crate_references(
    readme: str, tracked: set[str]
) -> tuple[dict[str, set[str]], dict[str, list[str]]]:
    """``({crate: python files its README row names}, {crate: parity test files it names})``.

    The README's crate table has the columns Crate, Ports, Python reference, Parity test. A token in
    backticks that is a tracked file, a glob that matches tracked files, or a directory prefix of them is
    a reference.
    """
    py_files = sorted(p for p in tracked if p.endswith(".py"))
    refs: dict[str, set[str]] = {}
    tests: dict[str, list[str]] = {}
    for line in readme.splitlines():
        m = re.match(r"^\| `(ds-[a-z-]+)` \|", line)
        if not m:
            continue
        cells = re.split(r"(?<!\\) \| ", line.strip().strip("|").strip())
        if len(cells) < 4:
            continue
        crate = m.group(1)
        found: set[str] = set()
        for tok in re.findall(r"`([^`]+)`", cells[-2]):
            for t in _expand_braces(tok):
                if t in tracked:
                    found.add(t)
                elif "*" in t:
                    found.update([f for f in py_files if fnmatch.fnmatchcase(f, t)])
                elif t.endswith("/"):
                    found.update(f for f in py_files if f.startswith(t))
        refs[crate] = found
        parity = []
        for tok in re.findall(r"`([^`]+)`", cells[-1]):
            path = f"rust/{tok}" if tok.startswith("ds-") else tok
            if path in tracked and path.endswith(".rs"):
                parity.append(path)
        tests[crate] = sorted(set(parity))
    return refs, tests


# ---------------------------------------------------------------------------------------------------
# Surfaces
# ---------------------------------------------------------------------------------------------------

#: ``(id, title, globs)``. The first surface with a matching glob places a file. A surface that
#: holds shipped files is a shipped surface and must name its Rust replacement or ``none yet``.
SURFACES: list[tuple[str, str, tuple[str, ...]]] = [
    (
        "ds-router",
        "`ds` entry point and router",
        (
            "interfaces/cli/ds.py",
            "interfaces/cli/ds_route.py",
            "interfaces/cli/ds_entry.py",
            "interfaces/cli/cli_utils.py",
            "compat.py",
        ),
    ),
    (
        "ds-commands",
        "`ds` commands",
        (
            "interfaces/cli/commands/*",
            "interfaces/cli/ds_*.py",
            "interfaces/cli/projection_cli.py",
        ),
    ),
    (
        "installer",
        "installer, setup, backup and runtime repair",
        (
            "core/self_install.py",
            "core/installed_*.py",
            "core/runtime_state.py",
            "interfaces/cli/setup*.py",
            "interfaces/cli/studio_backup.py",
            "interfaces/cli/runtime_*.py",
            "scripts/setup.py",
            "scripts/spool_restore.py",
            "scripts/runtime_state_hash_guard.py",
            "ds.cmd",
            "ds.ps1",
            "install.ps1",
            "install.sh",
        ),
    ),
    ("mcp-server", "MCP server", ("integrations/mcp/*",)),
    ("run-api", "run API server", ("integrations/run_api/*",)),
    ("spool-daemon", "spool ingestor daemon and spool library", ("spool/*",)),
    ("hook-emitters", "hook emitters", ("emitters/*", "interfaces/cli/statusline-command.sh")),
    (
        "gates",
        "pre-push and CI gates",
        ("core/gates/*", "canonical/policies/*", "canonical/rules.yml"),
    ),
    (
        "event-store",
        "event store, canonical types and registry",
        (
            "core/event_store/*",
            "canonical/*",
            "config/*",
            "core/events/*",
            "core/correlation/*",
        ),
    ),
    (
        "authority",
        "work orders, projects, milestones and the other authority modules",
        (
            "core/work_orders/*",
            "core/projects/*",
            "core/milestones/*",
            "core/clients/*",
            "core/profiles/*",
            "core/design_briefs/*",
            "core/prd/*",
            "core/decisions/*",
            "core/findings/*",
            "core/sdlc/*",
        ),
    ),
    ("verified-runs", "verified runs and contained execution", ("core/verified_runs/*",)),
    ("projections", "projection engine and projections", ("projections/*", "core/projections/*")),
    (
        "analytics",
        "analytics, telemetry, pricing and evals",
        (
            "core/analytics/*",
            "core/telemetry/*",
            "core/pricing/*",
            "core/eval/*",
        ),
    ),
    (
        "release-and-readiness",
        "release, publication and production-readiness checks",
        (
            "core/release/*",
            "core/production_readiness/*",
            "interfaces/cli/ci_gate.py",
            "interfaces/cli/lint_baseline.py",
            "interfaces/cli/check_migrations.py",
            "interfaces/cli/repo_publication_readiness.py",
            "interfaces/cli/spec_risk_check.py",
        ),
    ),
    (
        "packaging",
        "packaging and dependency manifests",
        (
            "pyproject.toml",
            "requirements*",
            ".flake8",
            "pyrightconfig.json",
            "setup.py",
        ),
    ),
    (
        "ci-and-build",
        "CI workflows, editor and container config, scripts and the SPARK build",
        (
            ".github/*",
            "Makefile",
            ".pre-commit-config.yaml",
            ".mcp.json",
            ".vscode/*",
            "Dockerfile*",
            "scripts/*",
            "kernel/*",
        ),
    ),
    (
        "golden-recorders",
        "golden fixture recorders and Rust parts that run Python",
        (
            "rust/*/tools/*",
            "rust/*",
        ),
    ),
    (
        "skill-templates",
        "security templates and their ETL scripts (shipped data)",
        ("templates/*",),
    ),
    (
        "other-shipped-modules",
        "remaining shipped modules of `core`, `interfaces` and `shared`",
        (
            "core/*",
            "interfaces/*",
            "shared/*",
            "integrations/*",
        ),
    ),
    ("tests", "the Python test suite", ("tests/*",)),
]

SURFACE_IDS = [s[0] for s in SURFACES]


def surface_of(path: str) -> str | None:
    for sid, _title, globs in SURFACES:
        if any(fnmatch.fnmatchcase(path, g) for g in globs):
            return sid
    return None


#: A shipped surface the Rust ports do not reach even in part, with the document that designs the
#: replacement (checked to exist). The inventory never invents a replacement: it names one only when a
#: crate's README row, a recorder or this table does.
DECLARED_CRATES: dict[str, tuple[str, str]] = {
    "ds-router": (
        "ds-cli",
        "`ds-rs ds` answers the routed commands before Python starts (rust/CUTOVER.md, Mechanism)",
    ),
    "ds-commands": (
        "ds-cli",
        "the clap and `ds-rs ds` compat layer carries the routed commands (rust/CUTOVER.md)",
    ),
}

DESIGNED_NOT_BUILT: dict[str, str] = {
    "installer": "rust/CUTOVER.md#appendix-installing-and-updating-without-python",
}


# ---------------------------------------------------------------------------------------------------
# The build
# ---------------------------------------------------------------------------------------------------


def _support_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return not name.startswith("test_") or path.startswith("tests/helpers/")


def classify_embedded(path: str, pack: Packaging) -> tuple[str, str] | None:
    """``(class, rule)`` for a non-Python file, or None when no rule places it."""
    if path.startswith("tests/"):
        return "test", "T1 under tests/"
    if path in USER_LAUNCHERS:
        return "shipped", "S3 user launcher"
    if path in USER_MANIFESTS:
        return "shipped", "S4 dependency manifest of the shipped application"
    if pack.root_data_file(path):
        return "shipped", "S5 shipped root data"
    if path.startswith("rust/") or path.startswith("kernel/"):
        return "tooling", "G4 Rust workspace or kernel tooling"
    if surface_of(path) in {"ci-and-build", "gates", "packaging"}:
        return "tooling", "G3 CI, build, gate or contributor configuration file"
    return None


def _scan_python(p: str, pack: Packaging, graphs: dict[str, Any]) -> dict[str, Any]:
    """The class, rule and reach of one ``.py`` file."""
    row: dict[str, Any] = {}
    mod = module_name(p)
    if p.startswith("tests/"):
        row.update({"class": "test", "rule": "T1 under tests/"})
    elif pack.packaged(p):
        if mod in graphs["user_reach"]:
            row.update(
                {
                    "class": "shipped",
                    "rule": "S1 packaged, reached from a user entry",
                    "reach": "entry",
                }
            )
        elif mod in graphs["tool_reach"]:
            row.update(
                {
                    "class": "tooling",
                    "rule": "G1 packaged, reached only from a CI, gate or script command",
                    "reach": "tooling-command",
                }
            )
        else:
            reach = "tests-only" if mod in graphs["tested_by_tests"] else "none"
            row.update(
                {"class": "shipped", "rule": "S2 packaged, reached from nothing", "reach": reach}
            )
    elif pack.root_data_file(p):
        row.update({"class": "shipped", "rule": "S5 shipped root data"})
    elif (
        p.startswith(("scripts/", "kernel/"))
        or fnmatch.fnmatchcase(p, "rust/*/tools/*.py")
        or p == "setup.py"
    ):
        row.update(
            {
                "class": "tooling",
                "rule": "G2 scripts, kernel, recorder or build hook outside the wheel",
            }
        )
    else:
        row.update({"class": "unclassified", "rule": "no rule places this Python file"})
    return row


def build(
    repo_root: Path = REPO_ROOT,
    tracked: list[str] | None = None,
    overlay: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The inventory: ``{"schema", "rows": [...], ...}``. ``overlay`` supplies the text of files that
    are not on disk (a test adds a file without writing one). Test dispositions are added by ``full``.
    """
    files = sorted(tracked if tracked is not None else tracked_files(repo_root))
    tracked_set = set(files)
    pack = Packaging(repo_root, overlay)
    texts: dict[str, str | None] = {}

    def text(path: str) -> str | None:
        if path not in texts:
            texts[path] = _read(repo_root, path, overlay)
        return texts[path]

    bearing = {
        p: k for p in files if (k := python_bearing(p, text(p) if _may_have_text(p) else None))
    }
    py_paths = [p for p, k in bearing.items() if k == "python"]

    facts = {
        p: file_facts(text(p) or "", module_name(p), p.endswith("__init__.py")) for p in py_paths
    }

    packaged = {module_name(p): p for p in py_paths if pack.packaged(p)}
    all_mods = {module_name(p): p for p in py_paths if not p.startswith("tests/")}
    pkg_graph = Graph(packaged, facts)
    user_reach = pkg_graph.reach(sorted({*pack.console_roots(), *USER_ENTRY_ROOTS}))

    # Tooling roots: what a CI, gate or script command names, and what a tooling script imports.
    tool_roots: set[str] = set()
    for p, k in bearing.items():
        if k != "embedded-python" or p in USER_LAUNCHERS or p.startswith(("tests/", "templates/")):
            continue
        for t in embedded_targets("\n".join(_code_lines(p, text(p) or ""))):
            mod = module_name(t) if t.endswith(".py") else t
            if mod in packaged:
                tool_roots.add(mod)
    for p in py_paths:
        if p.startswith(("scripts/", "kernel/", "rust/")) or p == "setup.py":
            for n in facts[p].imports:
                leaf = pkg_graph.leaf(n)
                if leaf:
                    tool_roots.add(leaf)
    tool_roots |= set(TOOLING_ENTRY_ROOTS)
    tool_reach = pkg_graph.reach(sorted(tool_roots))

    # What each test imports.
    lookup = Graph({**packaged, **all_mods}, {})
    path_to_mod = {path: mod for mod, path in all_mods.items()}
    test_imports: dict[str, Counter[str]] = {}
    for p in py_paths:
        if p.startswith("tests/"):
            c: Counter[str] = Counter()
            for n in facts[p].imports:
                leaf = lookup.leaf(n)
                if leaf:
                    c[leaf] += 1
            # A test that runs a module as a program or loads it by path names it in a string.
            for value in facts[p].strings:
                named = value.replace("\\", "/")
                if named in all_mods:
                    c[named] += 1
                elif named in path_to_mod:
                    c[path_to_mod[named]] += 1
                else:
                    for tok in _TARGET_SCRIPT.findall(named):
                        if tok in path_to_mod:
                            c[path_to_mod[tok]] += 1
            test_imports[p] = c
    graphs = {
        "user_reach": user_reach,
        "tool_reach": tool_reach,
        "tested_by_tests": {m for c in test_imports.values() for m in c},
    }

    # The Rust side.
    readme = _read(repo_root, "rust/README.md", overlay) or ""
    refs, parity = crate_references(readme, tracked_set)
    rust_of: dict[str, list[str]] = defaultdict(list)
    for crate, found in sorted(refs.items()):
        for f in sorted(found):
            rust_of[f].append(crate)
    oracle_sets: dict[str, set[str]] = defaultdict(set)
    for p in py_paths:
        if fnmatch.fnmatchcase(p, "rust/*/tools/*.py"):
            for n in facts[p].imports:
                leaf = lookup.leaf(n)
                if leaf in all_mods:
                    oracle_sets[all_mods[leaf]].add(p)

    rows: list[dict[str, Any]] = []
    for p in files:
        kind = bearing.get(p)
        if kind is None:
            continue
        src = text(p) or ""
        row: dict[str, Any] = {"path": p, "kind": kind, "owner": _owner(p)}
        if kind == "python":
            row.update(_scan_python(p, pack, graphs))
            if row["class"] == "test":
                row.update(_test_subject(p, test_imports.get(p, Counter())))
            else:
                row["rust"] = rust_of.get(p, [])
                row["oracle"] = sorted(oracle_sets.get(p, ()))
        elif kind == "rust-spawns-python":
            if "/tests/" in p:
                cls = "test"
            elif p.startswith("rust/ds-golden/"):
                cls = "tooling"
            else:
                cls = "shipped"
            row.update({"class": cls, "rule": "R1 Rust code that starts a Python interpreter"})
        else:
            placed = classify_embedded(p, pack)
            cls, rule = placed if placed else ("unclassified", "no rule places this file")
            row.update({"class": cls, "rule": rule})
            targets = embedded_targets("\n".join(_code_lines(p, src)))
            row["targets"] = targets
            row["unresolved_targets"] = (
                []
                if p.startswith(TARGETS_CHECKED_ELSEWHERE)
                else sorted(
                    t for t in targets if t.endswith(".py") and "/" in t and t not in tracked_set
                )
            )
        surf = surface_of(p)
        row["surface"] = surf if surf else "unclassified"
        rows.append(row)

    return {
        "schema": SCHEMA,
        "rows": rows,
        "crates": sorted(workspace_crates(repo_root, overlay)),
        "parity": parity,
        "cutover": _cutover(repo_root, overlay),
    }


def _may_have_text(path: str) -> bool:
    return not path.endswith((".png", ".jpg", ".ico", ".zip", ".whl", ".db"))


def _owner(path: str) -> str:
    parts = PurePosixPath(path).parts
    if len(parts) == 1:
        return "(root)"
    if (
        parts[0] in ("core", "interfaces", "rust", "tests", "templates", "canonical", "kernel")
        and len(parts) > 2
    ):
        return "/".join(parts[:2]) if parts[0] != "rust" else "/".join(parts[:2])
    return parts[0] if len(parts) > 1 else "(root)"


def _test_subject(path: str, imports: Counter[str]) -> dict[str, Any]:
    """The module a test is about: the imported module whose file name is in the test's name, then
    the most imported, then the path. Resolved to a file by ``assign_dispositions``."""
    stem = PurePosixPath(path).stem
    best: tuple[int, int, int, str] | None = None
    for mod, n in imports.items():
        base = mod.rpartition(".")[2]
        score = 2 if base and base in stem else 1
        key = (-score, -n, -mod.count("."), mod)
        if best is None or key < best:
            best = key
    return {"subject_module": best[3] if best else ""}


def assign_dispositions(inv: dict[str, Any], texts: dict[str, str]) -> None:
    """Resolve each test's subject module to its file and apply the disposition rules."""
    rows: list[dict[str, Any]] = inv["rows"]
    by_mod = {
        module_name(r["path"]): r for r in rows if r["kind"] == "python" and r["class"] != "test"
    }
    for r in rows:
        if r["class"] != "test" or r["kind"] != "python":
            continue
        subj = by_mod.get(r.pop("subject_module", ""))
        r["subject"] = subj["path"] if subj else ""
        r["surface"] = subj["surface"] if subj else "tests"
        src_text = texts.get(r["path"], "")
        if _FREEZE_MARKERS.search(src_text):
            r["disposition"], r["disposition_rule"] = (
                "freeze",
                "D1 drives the Rust port or the golden machinery",
            )
        elif _support_file(r["path"]):
            r["disposition"], r["disposition_rule"] = (
                "retire",
                "D2 support file of the Python suite",
            )
        elif subj and subj["class"] == "tooling":
            r["disposition"], r["disposition_rule"] = "retire", "D3 subject is tooling"
        elif subj and (subj.get("rust") or subj.get("oracle")):
            r["disposition"], r["disposition_rule"] = "freeze", "D4 subject has a Rust counterpart"
        elif subj:
            r["disposition"], r["disposition_rule"] = (
                "port",
                "D5 shipped subject, no Rust counterpart yet",
            )
        else:
            r["disposition"], r["disposition_rule"] = "port", "D6 no subject found"


def _cutover(repo_root: Path, overlay: dict[str, str] | None) -> dict[str, Any]:
    """The `ds` command counts, from ``core.gates.cutover_counts`` (the one place they are computed)."""
    if overlay is not None or not (repo_root / "interfaces/cli/ds_route.py").is_file():
        return {}
    sys.path.insert(0, str(repo_root))
    from core.gates import cutover_counts

    c = cutover_counts.compute()
    return {k: c[k] for k in ("groups", "leaves", "routed", "unrouted")} | {
        "per_group": {g: list(v) for g, v in sorted(c["per_group"].items())}
    }


def prepush_gates(repo_root: Path) -> list[dict[str, Any]]:
    """Each gate of ``canonical/policies/pre-push.yaml``: id, tier, and what runs it."""
    import yaml

    text = _read(repo_root, "canonical/policies/pre-push.yaml", None)
    if not text:
        return []
    out = []
    for g in yaml.safe_load(text).get("gates", []):
        cmd = [str(c) for c in g.get("command", [])]
        lang = "python" if cmd and re.fullmatch(r"py|python3?", cmd[0]) else "other"
        out.append(
            {
                "id": g["id"],
                "tier": g.get("tier", "blocking"),
                "runs": lang,
                "command": " ".join(cmd[:4]),
            }
        )
    return out


def full(
    repo_root: Path = REPO_ROOT,
    tracked: list[str] | None = None,
    overlay: dict[str, str] | None = None,
) -> dict[str, Any]:
    """``build`` plus the test dispositions (which need every row to exist first)."""
    files = sorted(tracked if tracked is not None else tracked_files(repo_root))
    inv = build(repo_root, files, overlay)
    texts = {
        r["path"]: _read(repo_root, r["path"], overlay) or ""
        for r in inv["rows"]
        if r["class"] == "test" and r["kind"] == "python"
    }
    assign_dispositions(inv, texts)
    inv["gates"] = prepush_gates(repo_root) if overlay is None else []
    return inv


# ---------------------------------------------------------------------------------------------------
# Surfaces: replacement or "none yet"
# ---------------------------------------------------------------------------------------------------


def surface_table(inv: dict[str, Any]) -> list[dict[str, Any]]:
    """One entry per surface that holds a non-test row. A surface with shipped rows names its Rust
    replacement (the crates whose README row names its files, or a declared one) or ``none yet``."""
    by_surface: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in inv["rows"]:
        if r["class"] != "test":
            by_surface[r["surface"]].append(r)
    titles = {sid: title for sid, title, _ in SURFACES}
    out = []
    for sid in SURFACE_IDS:
        rows = by_surface.get(sid)
        if not rows:
            continue
        shipped = [r for r in rows if r["class"] == "shipped"]
        crates = sorted(
            {c for r in shipped for c in r.get("rust", [])} | set(DECLARED_CRATES.get(sid, ())[:1])
        )
        if not shipped:
            replacement = "n/a: tooling"
        else:
            replacement = ", ".join(crates) if crates else "none yet"
        out.append(
            {
                "surface": sid,
                "title": titles[sid],
                "shipped_files": len(shipped),
                "tooling_files": len(rows) - len(shipped),
                "replacement": replacement,
                "crates": crates if shipped else [],
                "files_named_by_a_crate": sum(
                    1 for r in shipped if r.get("rust") or r.get("oracle")
                ),
                "designed": DESIGNED_NOT_BUILT.get(sid, "") if shipped else "",
            }
        )
    return out


# ---------------------------------------------------------------------------------------------------
# The committed file
# ---------------------------------------------------------------------------------------------------


def dumps(inv: dict[str, Any]) -> str:
    """The committed inventory, one fact per line, sorted by path. Counts of lines, tests and files per
    surface are not in it: they move with every edit and would make every Python change a conflict;
    the plan's tables carry them as a snapshot (see ``render_blocks``)."""
    surfaces = [
        {k: s[k] for k in ("surface", "title", "replacement", "crates", "designed")}
        for s in surface_table(inv)
    ]
    lines = ["{", '  "schema": %d,' % inv["schema"]]
    lines.append('  "generated_by": "py -m core.gates.python_inventory --write",')
    for key, items in (
        ("surfaces", surfaces),
        ("gates", inv.get("gates", [])),
        ("rows", inv["rows"]),
    ):
        lines.append(f'  "{key}": [')
        for i, item in enumerate(items):
            lines.append(
                "    " + json.dumps(item, sort_keys=True) + ("," if i < len(items) - 1 else "")
            )
        lines.append("  ]" + ("," if key != "rows" else ""))
    lines.append("}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------------------------------
# Problems (what the gate and the tests report)
# ---------------------------------------------------------------------------------------------------


def problems_in(inv: dict[str, Any], repo_root: Path = REPO_ROOT) -> list[str]:
    """Defects of a built inventory, independent of what is committed."""
    out: list[str] = []
    seen = Counter(r["path"] for r in inv["rows"])
    out.extend(
        f"{p}: appears {n} times in the inventory, once is allowed"
        for p, n in sorted(seen.items())
        if n > 1
    )
    for r in inv["rows"]:
        if r["class"] == "unclassified":
            out.append(
                f"{r['path']}: no rule classifies this {r['kind']} file; add one to core/gates/python_inventory.py"
            )
        elif r["surface"] == "unclassified":
            out.append(f"{r['path']}: no surface in SURFACES matches it")
        if (
            r["class"] == "test"
            and r["kind"] == "python"
            and r["disposition"] not in ("port", "freeze", "retire")
        ):
            out.append(f"{r['path']}: no test disposition")
    crates = set(inv["crates"])
    for s in surface_table(inv):
        if s["crates"] and not set(s["crates"]) <= crates:
            out.append(
                f"surface {s['surface']} names crates that are not in the workspace: {s['crates']}"
            )
        if s["designed"] and not _designed_exists(repo_root, s["designed"]):
            out.append(
                f"surface {s['surface']}: designed replacement {s['designed']} does not exist"
            )
    for root in (*USER_ENTRY_ROOTS, *TOOLING_ENTRY_ROOTS):
        if not (repo_root / (root.replace(".", "/") + ".py")).is_file():
            out.append(f"an entry root names {root}, which is not a file")
    return out


def _designed_exists(repo_root: Path, ref: str) -> bool:
    path, _, anchor = ref.partition("#")
    f = repo_root / path
    if not f.is_file():
        return False
    if not anchor:
        return True
    heading = re.sub(r"[^a-z0-9 -]", "", anchor.replace("-", " ").lower())
    for line in f.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") and re.sub(r"[^a-z0-9 ]", "", line.lstrip("# ").lower()) == heading:
            return True
    return False


def problems(repo_root: Path = REPO_ROOT) -> list[str]:
    try:
        refuse_unmerged(repo_root)
    except UnmergedIndex as e:
        return [str(e)]
    inv = full(repo_root)
    found = problems_in(inv, repo_root)
    committed = _read(repo_root, INVENTORY, None)
    fresh = dumps(inv)
    if committed is None:
        found.append(f"{INVENTORY} is missing; run `py -m core.gates.python_inventory --write`")
    elif committed.replace("\r\n", "\n") != fresh:
        found.append(
            f"{INVENTORY} is stale; run `py -m core.gates.python_inventory --write` and review the diff"
        )
    found.extend(plan_problems(repo_root, inv))
    return found


# ---------------------------------------------------------------------------------------------------
# The plan's generated blocks
# ---------------------------------------------------------------------------------------------------

_BLOCK = re.compile(
    r"(?P<head><!-- pi:begin (?P<name>[a-z-]+)[^\n]*-->\n)(?P<body>.*?)(?P<tail><!-- pi:end (?P=name) -->)",
    re.DOTALL,
)

#: A snapshot figure in the plan may differ from the live count by this much before the check fails.
#: Lines and test counts move with every edit, so an exact comparison would fail every Python change.
TOLERANCE = 0.25
TOLERANCE_FLOOR = 5


def _surface_sizes(inv: dict[str, Any], repo_root: Path) -> dict[str, dict[str, int]]:
    """Live lines and test counts per surface, for shipped, tooling and test rows."""
    out: dict[str, dict[str, int]] = {}
    for r in inv["rows"]:
        src = _read(repo_root, r["path"], None) or ""
        s = out.setdefault(
            r["surface"],
            {"files": 0, "lines": 0, "lines_non_test": 0, "test_files": 0, "test_functions": 0},
        )
        s["files"] += 1
        s["lines"] += len(src.splitlines())
        if r["class"] != "test":
            s["lines_non_test"] = s.get("lines_non_test", 0) + len(src.splitlines())
        if r["class"] == "test" and r["kind"] == "python":
            s["test_files"] += 1
            s["test_functions"] += file_facts(src, "", False).test_functions
    return out


#: Import name of each declared dependency whose distribution name differs.
IMPORT_NAMES = {
    "pyyaml": "yaml",
    "scikit-learn": "sklearn",
    "python-multipart": "multipart",
    "jinja2": "jinja2",
}


def _third_party(inv: dict[str, Any], repo_root: Path) -> list[tuple[str, int]]:
    """``(declared dependency, shipped Python files that import it)``, from ``pyproject.toml``."""
    text = _read(repo_root, "pyproject.toml", None) or ""
    deps = tomllib.loads(text).get("project", {}).get("dependencies", []) if text else []
    names = [re.split(r"[<>=!~ \[;]", d, 1)[0].strip() for d in deps]
    tops: dict[str, set[str]] = {}
    for r in inv["rows"]:
        if r["kind"] == "python" and r["class"] == "shipped":
            src = _read(repo_root, r["path"], None) or ""
            facts = file_facts(src, module_name(r["path"]), r["path"].endswith("__init__.py"))
            tops[r["path"]] = {n.split(".")[0] for n in facts.imports if n}
    out = []
    for dist in names:
        key = IMPORT_NAMES.get(dist.lower(), dist.lower().replace("-", "_"))
        out.append((dist, sum(1 for imp in tops.values() if key in {i.lower() for i in imp})))
    return out


def render_blocks(inv: dict[str, Any], repo_root: Path = REPO_ROOT) -> dict[str, str]:
    """The text of every generated block of the plan, by name."""
    rows = inv["rows"]
    sizes = _surface_sizes(inv, repo_root)
    blocks: dict[str, str] = {}

    # classes
    c: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    for r in rows:
        src = _read(repo_root, r["path"], None) or ""
        k = (r["class"], r["kind"])
        c[k][0] += 1
        c[k][1] += len(src.splitlines())
    t = ["| Class | Kind | Files | Lines |", "|---|---|---:|---:|"]
    for (cls, kind), (n, ln) in sorted(c.items()):
        t.append(f"| {cls} | {kind} | {n} | {ln} |")
    blocks["classes"] = "\n".join(t) + "\n"

    # surfaces
    t = [
        "| Surface | Shipped files | Tooling files | Lines | Test files | Test functions | Rust replacement |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for s_ in surface_table(inv):
        z = sizes.get(s_["surface"], {})
        t.append(
            f"| `{s_['surface']}` | {s_['shipped_files']} | {s_['tooling_files']} "
            f"| {z.get('lines_non_test', 0)} | {z.get('test_files', 0)} "
            f"| {z.get('test_functions', 0)} | {s_['replacement']} |"
        )
    blocks["surfaces"] = "\n".join(t) + "\n"

    # dispositions
    d: Counter[str] = Counter(
        r["disposition"] for r in rows if r["class"] == "test" and r["kind"] == "python"
    )
    t = ["| Disposition | Test files |", "|---|---:|"]
    for k in ("port", "freeze", "retire"):
        t.append(f"| {k} | {d.get(k, 0)} |")
    t.append(f"| all | {sum(d.values())} |")
    blocks["dispositions"] = "\n".join(t) + "\n"

    # reach (dead-code candidates)
    reach: Counter[str] = Counter(
        r["reach"] for r in rows if r["kind"] == "python" and "reach" in r
    )
    t = ["| Reached from | Packaged Python files |", "|---|---:|"]
    for k, n in sorted(reach.items()):
        t.append(f"| {k} | {n} |")
    blocks["reach"] = "\n".join(t) + "\n"

    # third-party packages the shipped Python imports
    t = ["| Declared dependency | Shipped files importing it |", "|---|---:|"]
    for dist, count in _third_party(inv, repo_root):
        t.append(f"| {dist} | {count} |")
    blocks["third-party"] = "\n".join(t) + "\n"

    # Rust code that starts Python, and files that name a Python file that does not exist
    t = ["| Rust file | Class |", "|---|---|"]
    for r in rows:
        if r["kind"] == "rust-spawns-python":
            t.append(f"| `{r['path']}` | {r['class']} |")
    blocks["rust-python"] = "\n".join(t) + "\n"
    t = ["| File | Python files it names that are not tracked |", "|---|---:|"]
    for r in rows:
        if r.get("unresolved_targets"):
            t.append(f"| `{r['path']}` | {len(r['unresolved_targets'])} |")
    blocks["dangling"] = "\n".join(t) + "\n"

    # gates
    g = inv.get("gates", [])
    n_py = sum(1 for x in g if x["runs"] == "python")
    blocks["gates"] = (
        f"{len(g)} gates in `canonical/policies/pre-push.yaml`; {n_py} of them are started as Python "
        f"commands.\n"
    )

    cut = inv.get("cutover") or {}
    if cut:
        blocks["ds-commands"] = (
            f"`ds` has {cut['groups']} command groups and {cut['leaves']} leaf commands; "
            f"{cut['routed']} are routed to Rust and {cut['unrouted']} run only in Python "
            "(`py -m core.gates.cutover_counts --print`).\n"
        )
    return blocks


def _figures(body: str) -> list[int]:
    return [int(x) for x in re.findall(r"(?<![\w.`-])\d+(?![\w.-])", body)]


def plan_problems(repo_root: Path, inv: dict[str, Any], text: str | None = None) -> list[str]:
    """The plan must exist, carry every block, and carry no stale snapshot and no typed count.
    ``text`` stands for the document when a test checks a changed copy."""
    if text is None:
        text = _read(repo_root, PLAN, None)
    if text is None:
        return [f"{PLAN} is missing"]
    text = text.replace("\r\n", "\n")
    found: dict[str, tuple[str, str]] = {
        m.group("name"): (m.group("head"), m.group("body")) for m in _BLOCK.finditer(text)
    }
    out: list[str] = []
    live = render_blocks(inv, repo_root)
    for name, fresh in live.items():
        if name not in found:
            out.append(f"{PLAN}: generated block {name!r} is missing")
            continue
        body = found[name][1]
        if _row_labels(body) != _row_labels(fresh):
            out.append(f"{PLAN}: block {name!r} lists different rows than the code; run --write")
            continue
        old, new = _figures(body), _figures(fresh)
        if not new:
            if body.strip() != fresh.strip():
                out.append(f"{PLAN}: block {name!r} differs from the code; run --write")
            continue
        if len(old) != len(new):
            out.append(f"{PLAN}: block {name!r} has a different shape; run --write")
            continue
        for a, b in zip(old, new):
            if abs(a - b) > max(TOLERANCE_FLOOR, TOLERANCE * max(a, b)):
                out.append(f"{PLAN}: block {name!r} says {a} where the code has {b}; run --write")
                break
    for name in found:
        if name not in live:
            out.append(f"{PLAN}: unknown generated block {name!r}")
    out.extend(_prose_figures(text))
    return out


def _row_labels(body: str) -> list[str]:
    labels = []
    for line in body.splitlines():
        if line.startswith("|") and not line.startswith("|---"):
            labels.append(line.split("|")[1].strip())
    return labels or [re.sub(r"\d+", "N", body.strip())]


#: A count of the nouns this module measures, typed in prose outside a generated block.
_PROSE_COUNT = re.compile(
    r"(?<![\w.#-])\d[\d,]*\s+(?:python\s+|tracked\s+|test\s+|shipped\s+)?"
    r"(?:files?|lines|gates|commands|surfaces|crates|tests|functions)\b",
    re.IGNORECASE,
)


def _prose_figures(text: str) -> list[str]:
    """A figure typed by hand: a number counting files, lines, gates, commands, surfaces, crates or
    tests, outside a generated block and outside fenced code."""
    stripped = _BLOCK.sub("", text)
    stripped = re.sub(r"```.*?```", "", stripped, flags=re.DOTALL)
    return [
        f"{PLAN}: a figure typed by hand ({m.group(0)!r}); state counts only inside generated blocks"
        for m in _PROSE_COUNT.finditer(stripped)
    ]


def write(repo_root: Path = REPO_ROOT) -> list[str]:
    """Rewrite the inventory and the plan's blocks; the files touched."""
    refuse_unmerged(repo_root)
    inv = full(repo_root)
    touched = []
    path = repo_root / INVENTORY
    fresh = dumps(inv)
    old = path.read_text(encoding="utf-8").replace("\r\n", "\n") if path.is_file() else None
    if old != fresh:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(fresh.encode("utf-8"))
        touched.append(INVENTORY)
    plan = repo_root / PLAN
    if plan.is_file():
        raw = plan.read_bytes().decode("utf-8")
        eol = "\r\n" if "\r\n" in raw else "\n"
        text = raw.replace("\r\n", "\n")
        blocks = render_blocks(inv, repo_root)

        def sub(m: re.Match[str]) -> str:
            name = m.group("name")
            if name not in blocks:
                return m.group(0)
            return m.group("head") + "\n" + blocks[name].rstrip("\n") + "\n\n" + m.group("tail")

        new = _BLOCK.sub(sub, text)
        if new != text:
            plan.write_bytes(new.replace("\n", eol).encode("utf-8"))
            touched.append(PLAN)
    return touched


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument(
        "--write", action="store_true", help="rewrite the inventory and the plan tables"
    )
    mode.add_argument(
        "--print", action="store_true", dest="show", help="print the headline figures"
    )
    args = ap.parse_args(argv)
    sys.path.insert(0, str(REPO_ROOT))
    if args.show:
        inv = full()
        for name, body in render_blocks(inv).items():
            print(f"[{name}]\n{body}")
        return 0
    if args.write:
        try:
            touched = write()
        except UnmergedIndex as e:
            print(e, file=sys.stderr)
            return 1
        print("rewrote: " + (", ".join(touched) if touched else "nothing (already current)"))
    found = problems()
    for line in found:
        print(line, file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
