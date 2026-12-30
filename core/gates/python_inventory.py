"""Every remaining piece of Python, classified, with what replaces it (work order PYRM-0).

Operator direction 2026-12-29: all remaining Python is removed, whatever is decided about the SPARK
core (``docs/architecture/kernel-language-split.md``). This module is the inventory that the removal
plan (``docs/architecture/python-removal-plan.md``) is written from. It is generated from the
checkout, never typed: the shards under ``canonical/python-removal/shards/`` are what ``--write``
produces, and ``tests/unit/test_python_inventory.py`` regenerates them and compares. A Python file
that no rule below places makes the check fail, so Python cannot grow somewhere nobody classified.

WHAT IS INVENTORIED (``python_bearing``). A tracked file is Python-bearing when it is

* ``python``: a ``.py``, ``.pyi`` or ``.pyw`` file, or any file whose first line is a ``#!`` naming a
  Python interpreter;
* ``python-notebook``: an ``.ipynb`` with a Python kernel and a code cell that holds a line that is not
  a comment or a magic (the code cells are the program; the output cells are data);
* ``embedded-python``: a file of an executable kind (workflow, policy manifest, shell script of any
  suffix or shebang, PowerShell or batch script, Makefile, Dockerfile, pre-commit config, packaging
  and dependency manifest, MCP or editor task config, Jinja template) that names a Python interpreter
  (``python``, ``python3``, ``py``, ``DS_PYTHON``, ``setup-python``, ``pip install``). Prose (``*.md``)
  is not an executable kind and is not inventoried, and neither is a directory of advice strings
  (``NOT_EXECUTED_PREFIXES``);
* ``rust-spawns-python``: a ``.rs`` file that reads ``DS_PYTHON``, starts a Python interpreter or
  calls a helper that does, outside comments (``core/gates/python_inventory_rust.py`` finds the
  helpers in the Rust sources). These are the places where deleting Python changes Rust code.

CLASSES (``_scan_python`` and ``classify_embedded``; the first rule that matches decides, and no match
is ``unclassified``):

* ``test``: a path under ``tests/``, and any non-Python test-driver file there.
* ``shipped``: reaches a user. A Python file that the wheel packages (``pyproject.toml``
  ``[tool.setuptools]`` packages and ``py-modules``, ``[tool.dream-studio]`` ``shipped-root-data``) is
  ``shipped`` when it is reachable from a user entry point: the console script of ``pyproject.toml``
  plus ``USER_ENTRY_ROOTS``. Reachable means imported (``ast``; imports inside functions and
  ``importlib.import_module`` with a literal included) or started or loaded without an import
  (``launch_targets``: a path built from constants, a command in a string, an interpreter argument
  list, ``-m``, a bare name resolved through ``sys.path``). A data file under shipped-root-data, the
  launchers ``ds.cmd`` ``ds.ps1`` ``install.*`` and the dependency manifests of the shipped
  application are ``shipped`` too.
* ``tooling``: build, CI or contributor tooling. A packaged file that no user entry reaches but a CI,
  gate or script command names (``-m module`` or a ``.py`` path) or a tooling file imports or starts, or
  that a test imports when a gate or CI command runs that test and its file name carries the module's
  name (``manifest_tests``: ``test_x.py`` for ``x``: the test is the module's gate);
  the Python under ``scripts/``, ``kernel/`` and ``rust/*/tools/`` (the golden recorders); ``setup.py``;
  and the workflow, manifest, Docker and script files that run Python.
* A packaged Python file that neither reaches is ``shipped`` with ``reach: tests-only`` or ``none``: it
  ships in the wheel and nothing runs it. These are deletions, not ports (see the plan).

Each row also carries its ``surface`` (``SURFACES``: the first glob that matches), its ``owner`` (the
package directory, or for a test the directory of the test), the Rust crates whose "Python reference"
column in ``rust/README.md`` names it (``rust``), what executes it as an oracle (``oracle``: a golden
recorder under ``rust/*/tools`` or a Rust test whose embedded Python imports it), what starts it when
only a launch reaches it (``launched_by``), and for a Python test its ``subject`` and ``disposition``.

TEST DISPOSITION (``DISPOSITION_RULES``; decided per test file, the first rule that matches wins).
Only a test whose subject is executed as an oracle is ``freeze``: a crate's README naming the subject
is not evidence that the test's behaviour is recorded. The cost of ``freeze`` (deleting the test with
the Python loses what the fixtures do not capture) is stated in the plan.

The subject of a test is the inventoried module it imports whose name best matches the test file's
name (the module's file name contained in the test's name scores 2, any other import scores 1), then
the module imported most often, then the path, and only if the test is *about* it (``_is_subject_of``):
the test's name or docstring names the module, or an assertion is about something the module provides
(``assert f(x) == y``, ``r = f(x)`` then ``assert r.ok``). A module that a test only calls to set something
up (``conn = bootstrap_database(db)`` then ``conn.execute(...)``) is a fixture, not the subject, and the
test is decided as one with no subject.

COMMITTED OUTPUT. One shard per top-level directory (``shard_key``), one row per line, so two changes in
different directories write different files and the same file only on adjacent lines. The plan quotes
the inventory in generated blocks that are compared exactly (``python_inventory_plan.py``).

Usage::

    python -m core.gates.python_inventory            # check the committed shards and plan; exit 1 if stale
    python -m core.gates.python_inventory --write    # rewrite the shards and the plan's tables
    python -m core.gates.python_inventory --report   # print the figures the plan does not carry (counts, lines, effort)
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

from core.gates import python_inventory_rust as rs

REPO_ROOT = Path(__file__).resolve().parents[2]

INVENTORY_DIR = "canonical/python-removal"
SHARD_DIR = INVENTORY_DIR + "/shards"
PLAN = "docs/architecture/python-removal-plan.md"
SCHEMA = 1

#: Programs started as programs, not imported by the console script. A root is a module that a user
#: or the operating system starts: the daemon and the servers. Each is checked to
#: exist, so a rename cannot leave a root that reaches nothing.
USER_ENTRY_ROOTS: dict[str, str] = {
    "interfaces.cli.ds": "the `ds` command tree, started by the launchers and `python -m`",
    "spool.ingestor": "the spool ingestor daemon",
    "integrations.mcp.app": "the MCP server (`ds mcp serve`)",
    "integrations.run_api.app": "the run API server",
}

#: Files whose Python mentions are about the shipped application and its users, not the contributor.
#: Programs that CI or a git hook starts and that no command line in the repository names.
TOOLING_ENTRY_ROOTS: dict[str, str] = {
    "core.gates.pre_push": "the pre-push gate runner, started by the git hook and by `python -m`",
}

#: A module that stays alive only because a registry above lists it must say what starts it, and the
#: launcher must be source that runs: ``(path, needle)`` is the file and the text in it that writes,
#: recognises or checks the launch (``_launch_evidence_problem`` says what a file may not be). A launcher
#: in the repository is found by the graph (a launcher script, a workflow, a gate or a test named for the
#: module) and needs no registration, so a module that is only listed, with no entry here, fails
#: ``problems_in``: a registration must not stand in for a launch, and a command that only a document
#: names is not run by anything (``ds_work_order.py`` was kept that way until DEF-58). The table is empty
#: because every entry it ever held (``ds_entry.py``, the Claude Code hook emitter) turned out to be
#: written and run by nothing in the repository and was deleted with its tests.
LAUNCHED_ELSEWHERE: dict[str, tuple[str, str]] = {}

#: Not code that runs: a launch named only here is a description of one.
_PROSE_SUFFIXES = (".md", ".rst", ".txt", ".mmd", ".html")
#: The languages a launcher is written in. A workflow is source only under ``.github/workflows``.
_LAUNCHER_SUFFIXES = (".py", ".rs", ".sh", ".ps1", ".cmd", ".bat")
_WORKFLOW_SUFFIXES = (".yml", ".yaml")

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
    "pyproject.toml",
)

#: Python source suffixes. ``.pyi`` is a stub, ``.pyw`` is source run by the windowed interpreter.
PY_SUFFIXES = (".py", ".pyi", ".pyw")
#: Script kinds name an interpreter in prose-free code: any mention outside a comment counts.
_SCRIPT_SUFFIXES = {".sh", ".bash", ".zsh", ".ksh", ".dash", ".ps1", ".cmd", ".bat"}
_SHELL_SHEBANG = re.compile(r"^#!.*\b(?:ba|z|da|k)?sh\b")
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
_PYNAME_WORD = r"(?:python3?(?:\.\d+)?|py)(?:\.exe)?(?![\w.-])"
#: A script runs Python when an interpreter is the command of a line (first word, or after ``;``, ``&&``,
#: ``|``, ``$(``, a backtick, ``&`` or a word such as ``exec`` or ``sudo``), is started in an exec form,
#: is the variable a Makefile or script keeps it in, or is installed from a package manager. The word in
#: a message (``echo "install python first"``) is none of these.
_CMD_POSITION = re.compile(
    r"(?:^|[;&|(`]\s*|\$\(\s*|\b(?:exec|sudo|env|time|nohup|xargs|then|do|else|RUN|CMD|ENTRYPOINT)\s+)"
    r"(?:[\w-]+=\S*\s+)*(?<![\w./-])" + _PYNAME_WORD,
    re.IGNORECASE | re.MULTILINE,
)
_PYTHON_VAR = re.compile(r"\$\(?\{?(?:PYTHON|PY)\b|%PYTHON%|\$env:DS_PYTHON", re.IGNORECASE)
_PYTHON_INSTALL = re.compile(
    r"\b(?:apt(?:-get)?|apk|yum|dnf|brew|choco|winget|scoop)\b[^\n]*\b(?:install|add)\b[^\n]*\bpython",
    re.IGNORECASE,
)
_MESSAGE_LINE = re.compile(
    r"^\s*(?:echo|printf|Write-Host|Write-Output|Write-Warning|Write-Error|Write-Verbose)\b",
    re.IGNORECASE,
)
#: A shell escape in a notebook cell that starts an interpreter (``!python -c 1``).
_NOTEBOOK_SHELL_PYTHON = re.compile(r"^\s*!\s*" + _PYNAME_WORD + r"\s", re.IGNORECASE)
_TARGET_MODULE = re.compile(r"(?<![\w-])-m[\s,]+[\"']?([A-Za-z_][\w.]*)")
#: A command written in a string: ``python interfaces/cli/x.py`` or ``py -3 x/y.py --flag``.
_COMMAND_PATH = re.compile(
    r"(?:^|[\s\"'`])(?:python3?|py)(?:\.exe)?\s+(?:-[\w.]+\s+)*((?:[\w.-]+[/\\])*[\w.-]+\.py[w]?)\b"
)
_TARGET_SCRIPT = re.compile(r"(?<![\w.])((?:[\w.-]+[/\\])*[\w.-]+\.py[w]?)\b")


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
}

#: Directories of such files. The commands inside are advice that a report shows to a person; no
#: Dream Studio code runs them, and a file that holds one is not embedded Python whatever the command.
NOT_EXECUTED_PREFIXES = {
    "templates/security/mitigations/": "remediation advice: `verification_test` strings that a "
    "report shows a person, run by nobody",
    INVENTORY_DIR + "/": "this inventory, which quotes the commands it found",
}

#: Manifests whose named files another test already resolves (``test_gate_manifests_name_real_files``).
TARGETS_CHECKED_ELSEWHERE = ("canonical/policies/", ".github/workflows/")


def _not_executed(path: str) -> bool:
    return path in NOT_EXECUTED or path.startswith(tuple(NOT_EXECUTED_PREFIXES))


def notebook_runs_python(text: str) -> bool:
    """A notebook is Python when its kernel is Python (or none is named) and a code cell holds a line
    that is not a comment or a magic: the code cells are the program, the output cells are data."""
    try:
        nb = json.loads(text)
    except ValueError:
        return False
    if not isinstance(nb, dict):
        return False
    meta = nb.get("metadata") or {}
    lang = (
        (meta.get("kernelspec") or {}).get("language")
        or (meta.get("language_info") or {}).get("name")
        or "python"
    )
    if str(lang).lower() != "python":
        return False
    for cell in nb.get("cells") or []:
        if not isinstance(cell, dict) or cell.get("cell_type") != "code":
            continue
        src = cell.get("source") or ""
        src = "".join(src) if isinstance(src, list) else str(src)
        if any(
            ln.strip() and not ln.lstrip().startswith(("#", "%", "!")) for ln in src.splitlines()
        ) or any(_NOTEBOOK_SHELL_PYTHON.match(ln) for ln in src.splitlines()):
            return True
    return False


def _script_runs_python(code: str) -> bool:
    """Whether script code runs, installs or names the interpreter as a command (see ``_CMD_POSITION``);
    lines that only print a message are skipped."""
    lines = [ln for ln in code.splitlines() if not _MESSAGE_LINE.match(ln)]
    body = "\n".join(lines)
    return bool(
        _EXEC_FORM.search(body)
        or _CMD_POSITION.search(body)
        or _PYTHON_VAR.search(body)
        or _PYTHON_INSTALL.search(body)
    )


def python_bearing(path: str, text: str | None) -> str | None:
    """``python``, ``python-notebook``, ``python-config``, ``embedded-python``, ``rust-spawns-python``
    or None."""
    if _is_data(path) or _not_executed(path):
        return None
    if path.endswith(PY_SUFFIXES):
        return "python"
    kind = _kind_of(path)
    if kind == "config":
        return "python-config"
    if text is None:
        return None
    if path.endswith(".ipynb"):
        return "python-notebook" if notebook_runs_python(text) else None
    first = text.split("\n", 1)[0]
    if _SHEBANG.match(first):
        return "python"
    if path.endswith(".rs"):
        return "rust-spawns-python" if rs.names_interpreter(text) else None
    code = "\n".join(_code_lines(path, text))
    if (kind == "script" or _SHELL_SHEBANG.match(first)) and _script_runs_python(code):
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


_TEST_PATH = re.compile(r"(?<![\w./-])(tests/[\w./-]+\.py)\b")


def manifest_tests(path: str, text: str) -> set[str]:
    """The test files a gate manifest or a workflow hands to pytest: the ``command`` of a gate, the
    ``run`` of a workflow step, the ``entry`` of a hook. Prose beside them (a ``fail_hint``) names tests
    too and is not a command."""
    if PurePosixPath(path).suffix not in (".yml", ".yaml"):
        return set()
    import yaml

    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return set()
    found: set[str] = set()

    def walk(node: Any, key: str = "") -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, str(k))
        elif isinstance(node, list):
            if key == "command":
                found.update(_TEST_PATH.findall(" ".join(str(x) for x in node)))
            else:
                for v in node:
                    walk(v, key)
        elif isinstance(node, str) and key in ("command", "run", "entry"):
            found.update(_TEST_PATH.findall(node))

    walk(doc)
    return found


def _named_for(test_path: str, module: str) -> bool:
    """Whether the test's file name carries the module's name (``test_x.py`` for ``x``)."""
    stem = module.rsplit(".", 1)[-1]
    return f"_{stem}_" in f"_{PurePosixPath(test_path).stem}_"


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
        project = data.get("project", {})
        self.scripts: dict[str, str] = {
            **project.get("scripts", {}),
            **project.get("gui-scripts", {}),
        }
        # ``[project.entry-points.<group>]``: a plugin another program loads by name (``pytest11``, an
        # application's own group) is started without an import in this repository.
        for group, table in (project.get("entry-points") or {}).items():
            for name, target in table.items():
                self.scripts[f"{group}:{name}"] = target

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
        return sorted({v.split(":")[0].split("[")[0].strip() for v in self.scripts.values()})


# ---------------------------------------------------------------------------------------------------
# Import graph
# ---------------------------------------------------------------------------------------------------


def module_name(path: str) -> str:
    m = PurePosixPath(path).with_suffix("").as_posix().replace("/", ".")
    return m.removesuffix(".__init__")


class Facts(NamedTuple):
    """What the inventory reads out of one Python file, parsed once."""

    imports: frozenset[str]
    strings: frozenset[str]  # string constants that are not docstrings
    test_functions: int
    paths: frozenset[str]  # paths built by ``/``, ``join``, ``Path(...)`` and ``with_name``
    modules_run: frozenset[str]  # dotted names run with ``-m`` or ``runpy.run_module``
    top_defs: frozenset[str]  # functions defined at module level
    daemon_loop: bool = False  # a ``while`` loop that sleeps, in a file that handles signals
    used_names: frozenset[str] = frozenset()  # ``"module:name"``: what it takes from each module
    asserted_names: frozenset[str] = frozenset()  # ``"module:name"``: what its assertions are about
    docstring: str = ""  # the module docstring


_EMPTY_FACTS = Facts(frozenset(), frozenset(), 0, frozenset(), frozenset(), frozenset())
_JOINERS = {"join", "joinpath", "Path", "PurePath", "PurePosixPath", "PureWindowsPath"}


def _import_names(n: ast.AST, pkg: str) -> set[str]:
    """Dotted names one node imports (``import``, ``from``, ``import_module`` with a literal)."""
    out: set[str] = set()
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


def _names_interpreter(node: ast.AST) -> bool:
    """``sys.executable``, ``"python"``, ``"py"`` or a name such as ``python`` or ``exe``."""
    if isinstance(node, ast.Attribute):
        return node.attr == "executable"
    if isinstance(node, ast.Name):
        return node.id.lower() in {"python", "py", "exe", "interpreter", "python_exe"}
    return _str(node) in ("python", "python3", "py")


def _dotted(node: ast.AST) -> list[str]:
    """``a.b.c`` as ``["a", "b", "c"]``; empty when the chain does not start at a plain name."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return [node.id, *reversed(parts)]
    return []


def _bindings(nodes: list[ast.AST], pkg: str) -> tuple[set[str], dict[str, str], dict[str, str]]:
    """``(used, modules, names)`` of the imports in ``nodes``: ``used`` is ``"module:name"`` for every
    ``from m import n``; ``modules`` maps a local name to the dotted module or package it binds
    (``import m as x``, ``from p import m``); ``names`` maps a local name to ``"module:name"``."""
    bound: dict[str, str] = {}
    names: dict[str, str] = {}
    used: set[str] = set()
    for n in nodes:
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.asname:
                    bound[a.asname] = a.name
                else:
                    bound[a.name.split(".")[0]] = a.name.split(".")[0]
        elif isinstance(n, ast.ImportFrom):
            if n.level:
                base = pkg.split(".") if pkg else []
                base = base[: max(len(base) - (n.level - 1), 0)]
                b = ".".join(base + ([n.module] if n.module else []))
            else:
                b = n.module or ""
            for a in n.names:
                if a.name != "*" and b:
                    used.add(f"{b}:{a.name}")
                    bound[a.asname or a.name] = f"{b}.{a.name}"
                    names[a.asname or a.name] = f"{b}:{a.name}"
    return used, bound, names


def _chain_pairs(node: ast.AST, bound: dict[str, str]) -> set[str]:
    """``"module:name"`` for an attribute chain that starts at an imported module (``x.f``, ``x.y.g``)."""
    chain = _dotted(node)
    out: set[str] = set()
    if chain and chain[0] in bound:
        base = bound[chain[0]]
        for i in range(1, len(chain)):
            out.add(f"{base}:{chain[i]}")
            base = f"{base}.{chain[i]}"
    return out


def _used_names(nodes: list[ast.AST], pkg: str) -> set[str]:
    """``"module:name"`` for what a file takes from a module: ``from m import n`` and the attributes it
    reads from a module it imported (``import m as x`` then ``x.f``; ``from p import m`` then ``m.f``).
    """
    used, bound, _names = _bindings(nodes, pkg)
    for n in nodes:
        if isinstance(n, ast.Attribute):
            used |= _chain_pairs(n, bound)
    return used


def _call_target(call: ast.Call, bound: dict[str, str], names: dict[str, str]) -> set[str]:
    f = call.func
    if isinstance(f, ast.Name) and f.id in names:
        return {names[f.id]}
    return _chain_pairs(f, bound) if isinstance(f, ast.Attribute) else set()


def _method_bases(expr: ast.AST) -> set[int]:
    """Ids of the ``Name`` nodes that are only the base of a method call (``conn`` in
    ``conn.execute(...)``): such a name is used, not inspected."""
    out: set[int] = set()
    for c in ast.walk(expr):
        if isinstance(c, ast.Call):
            node = c.func
            while isinstance(node, (ast.Attribute, ast.Subscript)):
                node = node.value
            if isinstance(node, ast.Name):
                out.add(id(node))
    return out


def _assertion_regions(scope: ast.AST) -> list[ast.AST]:
    """The expressions a test's verdict rests on: an ``assert``, the arguments of ``assert*`` calls,
    and everything inside ``with pytest.raises(...)``."""
    regions: list[ast.AST] = []
    for n in ast.walk(scope):
        if isinstance(n, ast.Assert):
            regions.append(n.test)
        elif isinstance(n, ast.Call):
            name = getattr(n.func, "attr", getattr(n.func, "id", ""))
            if name.startswith(("assert", "fail")):
                regions.extend([*n.args, *(k.value for k in n.keywords)])
        elif isinstance(n, (ast.With, ast.AsyncWith)):
            for item in n.items:
                ctx = item.context_expr
                label = (
                    getattr(getattr(ctx, "func", None), "attr", "")
                    if isinstance(ctx, ast.Call)
                    else ""
                )
                if label in ("raises", "warns", "deprecated_call"):
                    regions.extend(n.body)
    return regions


def _asserted_names(tree: ast.AST, pkg: str) -> set[str]:
    """``"module:name"`` for what the assertions of a file are about, as against what it only uses to
    set something up. A name counts when it appears in an assertion: a call of it, ``m.f`` or the name
    itself (``assert f(x) == y``), or a variable that holds the result of calling it and is inspected
    as a whole (``r = f(x)`` then ``assert r == y`` or ``assert r.ok``). A result that is only the base
    of a method call (``conn = bootstrap(db)`` then ``conn.execute(...)``) is a fixture, not a subject.
    """
    nodes = list(ast.walk(tree))
    _used, bound, names = _bindings(nodes, pkg)
    out: set[str] = set()
    scopes = [n for n in nodes if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))] or [tree]
    for scope in scopes:
        results: dict[str, set[str]] = defaultdict(set)
        for n in ast.walk(scope):
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call):
                pairs = _call_target(n.value, bound, names)
                for t in n.targets:
                    if pairs and isinstance(t, ast.Name):
                        results[t.id] |= pairs
        for region in _assertion_regions(scope):
            skip = _method_bases(region)
            for c in ast.walk(region):
                if isinstance(c, ast.Call):
                    out |= _call_target(c, bound, names)
                elif isinstance(c, ast.Attribute):
                    out |= _chain_pairs(c, bound)
                elif isinstance(c, ast.Name):
                    if c.id in names:
                        out.add(names[c.id])
                    if c.id in results and id(c) not in skip:
                        out |= results[c.id]
    return out


def _str(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _division_chain(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _division_chain(node.left) + _division_chain(node.right)
    return [node]


def _constant_tail(nodes: list[ast.AST]) -> str:
    """The run of string constants at the end of ``nodes`` joined as a path (``""`` when none)."""
    run: list[str] = []
    for n in reversed(nodes):
        c = _str(n)
        if c is None:
            break
        run.append(c.replace("\\", "/"))
    return "/".join(reversed(run))


def _paths_and_modules(n: ast.AST, inner: set[int], paths: set[str], modules: set[str]) -> None:
    """Adds to ``paths`` what one node builds (``root / "a" / "b.py"``, ``os.path.join(x, "a",
    "b.py")``, ``Path(__file__).with_name("b.py")``) and to ``modules`` what it runs (``[exe, "-m",
    "pkg.mod"]``, ``runpy.run_module("pkg.mod")``)."""
    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div):
        if id(n) not in inner:
            tail = _constant_tail(_division_chain(n))
            if tail:
                paths.add(tail)
    elif isinstance(n, ast.Call):
        fn = n.func
        name = getattr(fn, "attr", getattr(fn, "id", ""))
        if name in _JOINERS:
            tail = _constant_tail(list(n.args))
            if tail:
                paths.add(tail)
        elif name == "with_name" and n.args and _str(n.args[0]):
            paths.add(str(_str(n.args[0])))
        elif (
            name == "replace"
            and isinstance(fn, ast.Attribute)
            and any(isinstance(c, ast.Name) and c.id == "__file__" for c in ast.walk(fn.value))
        ):
            # ``__file__.replace("a.py", "b.py")``: the sibling the new name points at.
            paths.update(
                v.replace("\\", "/")
                for a in n.args[1:2]
                if (v := _str(a)) and v.endswith(PY_SUFFIXES)
            )
        elif name == "run_module" and n.args and _str(n.args[0]):
            modules.add(str(_str(n.args[0])))
    elif isinstance(n, (ast.List, ast.Tuple)):
        elts = [_str(e) for e in n.elts]
        for i, c in enumerate(elts[:-1]):
            nxt = elts[i + 1]
            if c == "-m" and nxt and re.fullmatch(r"[A-Za-z_][\w.]*", nxt):
                modules.add(nxt)
        if any(_names_interpreter(e) for e in n.elts):  # an argv: ``[sys.executable, "x.py", ...]``
            paths.update(c.replace("\\", "/") for c in elts if c and c.endswith(PY_SUFFIXES))


@functools.lru_cache(maxsize=None)
def file_facts(src: str, module: str, is_pkg: bool) -> Facts:
    """What ``src`` imports, builds and defines (empty when it does not parse), read in one walk.
    Cached on the text, so a second run over an unchanged tree parses nothing."""
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError):
        return _EMPTY_FACTS
    pkg = module if is_pkg else module.rpartition(".")[0]
    nodes = list(ast.walk(tree))
    docs = {
        id(n.body[0].value)
        for n in nodes
        if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and n.body
        and isinstance(n.body[0], ast.Expr)
        and _str(n.body[0].value) is not None
    }
    inner = {
        id(c)
        for n in nodes
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div)
        for c in (n.left, n.right)
        if isinstance(c, ast.BinOp)
    }
    imports: set[str] = set()
    strings: set[str] = set()
    paths: set[str] = set()
    modules: set[str] = set()
    tests = 0
    sleeps_in_loop = handles_signals = False
    for n in nodes:
        imports |= _import_names(n, pkg)
        _paths_and_modules(n, inner, paths, modules)
        if isinstance(n, ast.Constant):
            if isinstance(n.value, str) and len(n.value) < 300 and id(n) not in docs:
                strings.add(n.value)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test"):
            tests += 1
        elif isinstance(n, ast.While):
            sleeps_in_loop = sleeps_in_loop or any(
                isinstance(c, ast.Call)
                and getattr(c.func, "attr", getattr(c.func, "id", "")) == "sleep"
                for c in ast.walk(n)
            )
        elif (
            isinstance(n, ast.Call)
            and getattr(n.func, "attr", "") == "signal"
            and getattr(n.func.value, "id", "") == "signal"  # type: ignore[attr-defined]
        ):
            handles_signals = True
    for value in strings:
        modules.update(m.group(1) for m in _TARGET_MODULE.finditer(value))
    top = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    return Facts(
        frozenset(imports),
        frozenset(strings),
        tests,
        frozenset(paths),
        frozenset(modules),
        frozenset(top),
        sleeps_in_loop and handles_signals,
        frozenset(_used_names(nodes, pkg)),
        frozenset(_asserted_names(tree, pkg)),
        (ast.get_docstring(tree) or "")[:2000],
    )


def _ancestors(path: str) -> list[str]:
    """The directories a script run from ``path`` can resolve a relative name against: its own, then
    each parent up to the root (``""``)."""
    parts = PurePosixPath(path).parent.parts
    return ["/".join(parts[:i]) for i in range(len(parts), -1, -1)]


def launch_targets(path: str, facts: Facts, tracked_py: set[str]) -> set[str]:
    """The tracked Python files that ``path`` starts or loads without importing them statically.

    The forms (each has a test): a path built from constants and resolved against the file's own
    directory or one above it (``Path(__file__).with_name("x.py")``, ``root / "a" / "x.py"``); a path
    written in a string (``"interfaces/cli/x.py"``, ``"run python interfaces/cli/x.py"``); a module run
    with ``-m`` or ``runpy``; a bare name that only resolves because the script's directory is on
    ``sys.path`` (``importlib.import_module("x")``, ``import x`` after ``sys.path.insert``)."""
    found: set[str] = set()
    ancestors = _ancestors(path)
    candidates: set[str] = {p.replace("\\", "/") for p in facts.paths if p.endswith(PY_SUFFIXES)}
    for value in facts.strings:
        candidates.update(m.group(1).replace("\\", "/") for m in _COMMAND_PATH.finditer(value))
    for c in candidates:
        for a in ancestors:
            joined = f"{a}/{c}" if a else c
            if joined in tracked_py:
                found.add(joined)
                break
    for name in facts.modules_run:
        # ``-m pkg`` runs ``pkg/__main__.py``; ``-m pkg.mod`` runs ``pkg/mod.py``.
        for ext in (".py", "/__init__.py", "/__main__.py"):
            if name.replace(".", "/") + ext in tracked_py:
                found.add(name.replace(".", "/") + ext)
    for name in facts.imports:
        if "." in name or name in sys.stdlib_module_names:
            continue
        for a in ancestors:
            for ext in (".py", "/__init__.py"):
                joined = f"{a}/{name}{ext}" if a else f"{name}{ext}"
                if joined in tracked_py and joined != path:
                    found.add(joined)
    found.discard(path)
    return found


class Graph:
    """Static import graph over the modules a name map knows, plus the edges a launch adds."""

    def __init__(self, modules: dict[str, str], facts: dict[str, Facts]) -> None:
        self.modules = modules  # dotted module -> path
        self.edges: dict[str, set[str]] = {}
        self.launches: dict[str, set[str]] = {}
        self.longest: dict[str, set[str]] = {}
        for mod, path in modules.items():
            names = facts[path].imports if path in facts else frozenset()
            self.edges[mod] = {m for n in names for m in self._prefixes(n)}
            self.longest[mod] = {m for m in (self._leaf(n) for n in names) if m}
            self.launches[mod] = set()

    def add_launch(self, mod: str, target: str) -> None:
        if mod in self.launches and target in self.modules:
            self.launches[mod].add(target)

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

    def reach(self, roots: list[str], launches: bool = True) -> set[str]:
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
            if launches:
                stack.extend(self.launches.get(x, ()))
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


class CrateTable(NamedTuple):
    """What ``rust/README.md``'s crate table says about the Python files."""

    refs: dict[str, set[str]]  # crate -> Python files its "Python reference" cell names
    parity: dict[str, list[str]]  # crate -> parity test files its last cell names
    named: dict[str, dict[str, list[str] | None]]  # crate -> file -> functions it lists (None: all)
    companions: dict[str, set[str]]  # crate with no Python reference -> files it was built for
    in_part: set[str]  # crates whose reference cell says "in part"


_NAMED_FILE = re.compile(r"`([^`]+)`(?:\s*\(((?:`[^`]+`[,\s]*)+)\))?")


def crate_references(readme: str, tracked: set[str]) -> CrateTable:
    """The README's crate table has the columns Crate, Ports, Python reference, Parity test. A token in
    backticks that is a tracked file, a glob that matches tracked files, or a directory prefix of them is
    a reference; a file followed by a parenthesised list of names is referenced for those functions only.
    A crate whose reference cell starts with ``none`` and names a Python file is a companion of it: code
    written for that file's surface, calling none of its functions."""
    py_files = sorted(p for p in tracked if p.endswith(".py"))
    by_name: dict[str, list[str]] = defaultdict(list)
    for f in py_files:
        by_name[PurePosixPath(f).name].append(f)
    refs: dict[str, set[str]] = {}
    tests: dict[str, list[str]] = {}
    named: dict[str, dict[str, list[str] | None]] = {}
    companions: dict[str, set[str]] = {}
    in_part: set[str] = set()
    for line in readme.splitlines():
        m = re.match(r"^\| `(ds-[a-z-]+)` \|", line)
        if not m:
            continue
        cells = re.split(r"(?<!\\) \| ", line.strip().strip("|").strip())
        if len(cells) < 4:
            continue
        crate = m.group(1)
        found: set[str] = set()
        functions: dict[str, list[str] | None] = {}
        companions.setdefault(crate, set())
        # A crate that ports several things has a Ports | Python reference | Parity test group for each
        # (``ds-native``: the containment and egress it was built new for, and the function index it
        # ports), written as one row, so the reference cells are the third, fifth, seventh...: read each
        # of them, not only the third. The cells between are prose and parity tests.
        for cell in cells[2::2]:
            for nm in _NAMED_FILE.finditer(cell):
                names = re.findall(r"`([^`]+)`", nm.group(2)) if nm.group(2) else None
                for t in _expand_braces(nm.group(1)):
                    hits: list[str] = []
                    if t in tracked:
                        hits = [t] if t.endswith(".py") else []
                    elif "*" in t:
                        hits = [f for f in py_files if fnmatch.fnmatchcase(f, t)]
                    elif t.endswith("/"):
                        hits = [f for f in py_files if f.startswith(t)]
                    for h in hits:
                        if not h.startswith("tests/"):
                            found.add(h)
                            functions[h] = names
            if cell.strip().lower().startswith("none"):
                companions[crate] |= {
                    by_name[PurePosixPath(t).name][0]
                    for t in re.findall(r"`([^`]+\.py)`", cell)
                    if len(by_name.get(PurePosixPath(t).name, [])) == 1
                }
        refs[crate] = found
        named[crate] = functions
        if not companions[crate]:
            del companions[crate]
        if "in part" in cells[2].lower():
            in_part.add(crate)
        parity = []
        for tok in re.findall(r"`([^`]+)`", " | ".join(cells[3:])):
            path = f"rust/{tok}" if tok.startswith("ds-") else tok
            if path in tracked and path.endswith(".rs"):
                parity.append(path)
        tests[crate] = sorted(set(parity))
    return CrateTable(refs, tests, named, companions, in_part)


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
            "interfaces/cli/cli_utils.py",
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
            "interfaces/cli/repo_publication_readiness.py",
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
        "user-project-python",
        "Rust that runs the user's own project tests with a Python interpreter",
        ("rust/ds-checks/src/executor.rs", "rust/ds-cli/src/main.rs"),
    ),
    (
        "golden-recorders",
        "golden fixture recorders and the harness that runs them",
        ("rust/*/tools/*", "rust/tools/*", "rust/ds-golden/*"),
    ),
    (
        "rust-oracle-tests",
        "Rust parity tests that run the live Python reference",
        ("rust/*/tests/*", "rust/*/src/*"),
    ),
    (
        "skill-templates",
        "security templates and their ETL scripts (shipped data)",
        ("templates/*",),
    ),
    (
        "other-shipped-modules",
        "remaining shipped modules of `core` and `interfaces`",
        (
            "core/*",
            "interfaces/*",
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
    """The class, rule and reach of one Python file."""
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
        if mod in graphs["launched"]:
            row["launched_by"] = graphs["launched"][mod]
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


def _rust_python_imports(text: str, lookup: Graph) -> set[str]:
    """Modules that the Python code embedded in a Rust file imports: ``import x.y``, ``from x import``
    and the ``"x.y:Class"`` names the replay helpers take."""
    found = set()
    for m in _RUST_PY_IMPORT.finditer(text):
        leaf = lookup.leaf(m.group(1) or m.group(2))
        if leaf:
            found.add(leaf)
    return found


_RUST_FROM_IMPORT = re.compile(r"\bfrom\s+([A-Za-z_][\w.]*)\s+import\s+\(?([\w ,]+)")
_RUST_DOTTED = re.compile(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\b")


def _rust_python_names(text: str, modules: dict[str, str]) -> set[tuple[str, str]]:
    """``(module, name)`` for what the Python embedded in a Rust file takes from an inventoried module:
    ``from m import a, b``, ``m.f`` written out in full, and the ``"m:Class"`` names of the replay
    helpers."""
    found: set[tuple[str, str]] = set()
    for m in _RUST_FROM_IMPORT.finditer(text):
        if m.group(1) in modules:
            found.update(
                (m.group(1), n.split(" as ")[0].strip())
                for n in m.group(2).split(",")
                if n.strip() and n.strip() != "import"
            )
    for m in _RUST_DOTTED.finditer(text):
        parts = m.group(0).split(".")
        for i in range(1, len(parts)):
            if ".".join(parts[:i]) in modules:
                found.add((".".join(parts[:i]), parts[i]))
    for m in re.finditer(r'"([A-Za-z_][\w.]*):(\w+)"', text):
        if m.group(1) in modules:
            found.add((m.group(1), m.group(2)))
    return found


_RUST_PY_IMPORT = re.compile(
    r"(?:^|[\s\"\\;(`'])(?:from|import)\s+([A-Za-z_]\w*(?:\.\w+)*)"
    r"|\"([A-Za-z_]\w*(?:\.\w+)+)(?::\w+)?\""
)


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
    # Rust files that run Python through a helper are found from every Rust source at once.
    rust_hits = rs.run_python(
        {
            p: text(p) or ""
            for p in files
            if p.endswith(".rs") and not _is_data(p) and not _not_executed(p)
        }
    )
    for p in rust_hits:
        bearing[p] = "rust-spawns-python"
    py_paths = [p for p, k in bearing.items() if k == "python"]

    facts = {
        p: file_facts(text(p) or "", module_name(p), p.endswith("__init__.py")) for p in py_paths
    }
    tracked_py = set(py_paths)

    packaged = {module_name(p): p for p in py_paths if pack.packaged(p)}
    all_mods = {module_name(p): p for p in py_paths if not p.startswith("tests/")}
    path_to_pkg = {path: mod for mod, path in packaged.items()}
    pkg_graph = Graph(packaged, facts)
    launches = {p: launch_targets(p, facts[p], tracked_py) for p in py_paths}
    for p, targets in launches.items():
        if p in path_to_pkg:
            for t in targets:
                if t in path_to_pkg:
                    pkg_graph.add_launch(path_to_pkg[p], path_to_pkg[t])
    user_roots = sorted({*pack.console_roots(), *USER_ENTRY_ROOTS})
    user_reach = pkg_graph.reach(user_roots)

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
    # Tooling roots: what a CI, gate or script command names, and what a tooling script imports or starts.
    tool_roots: set[str] = set()
    gate_tests: set[str] = set()
    for p, k in bearing.items():
        if k != "embedded-python" or p in USER_LAUNCHERS or p.startswith(("tests/", "templates/")):
            continue
        gate_tests |= manifest_tests(p, text(p) or "")
        for t in embedded_targets("\n".join(_code_lines(p, text(p) or ""))):
            mod = module_name(t) if t.endswith(PY_SUFFIXES) else t
            for candidate in (mod, f"{mod}.__main__"):  # ``python -m pkg`` runs ``pkg.__main__``
                if candidate in packaged:
                    tool_roots.add(candidate)
    # A test that a gate or CI command runs, and that is named for a module it imports, is that
    # module's gate: the test runs the module over this repository and the push or CI reads the answer.
    for p in gate_tests & test_imports.keys():
        tool_roots |= {m for m in test_imports[p] if m in packaged and _named_for(p, m)}
    tooling_scripts = [
        p for p in py_paths if p.startswith(("scripts/", "kernel/", "rust/")) or p == "setup.py"
    ]
    for p in tooling_scripts:
        for n in facts[p].imports:
            leaf = pkg_graph.leaf(n)
            if leaf:
                tool_roots.add(leaf)
    found_tool_roots = set(tool_roots)
    tool_roots |= set(TOOLING_ENTRY_ROOTS)
    started_by_scripts = {
        path_to_pkg[t] for p in tooling_scripts for t in launches[p] if t in path_to_pkg
    }
    tool_reach = pkg_graph.reach(sorted(tool_roots | started_by_scripts))

    # What the registries alone keep alive: reached from their roots and from nothing else.
    elsewhere = pkg_graph.reach(sorted(set(pack.console_roots()))) | pkg_graph.reach(
        sorted(found_tool_roots | started_by_scripts)
    )
    registered_only = sorted(
        m for m in (*USER_ENTRY_ROOTS, *TOOLING_ENTRY_ROOTS) if m in packaged and m not in elsewhere
    )

    # A module that only a launch reaches: reached with the launch edges, not without them.
    # Each side is compared with itself: a module a tool imports is still launched, for the shipped
    # product, when only a launch reaches it from a user entry.
    only_launched = (user_reach - pkg_graph.reach(user_roots, launches=False)) | (
        tool_reach - pkg_graph.reach(sorted(tool_roots), launches=False)
    )
    live_files = {packaged[m] for m in user_reach | tool_reach} | set(tooling_scripts)
    launched: dict[str, list[str]] = {}
    for m in only_launched:
        # A module that a launched module imports is live too, but nothing launches it: no launcher, no entry.
        launchers = sorted(
            p for p in live_files if p != packaged[m] and packaged[m] in launches.get(p, ())
        )
        if launchers:
            launched[m] = launchers

    graphs = {
        "user_reach": user_reach,
        "tool_reach": tool_reach,
        "tested_by_tests": {m for c in test_imports.values() for m in c},
        "launched": launched,
    }

    # The Rust side.
    readme = _read(repo_root, "rust/README.md", overlay) or ""
    crates = crate_references(readme, tracked_set)
    rust_of: dict[str, list[str]] = defaultdict(list)
    for crate, found in sorted(crates.refs.items()):
        for f in sorted(found):
            rust_of[f].append(crate)
    # What executes a module as the reference of a port: a golden recorder that imports it, or a Rust
    # test whose embedded Python imports it.
    oracle_sets: dict[str, set[str]] = defaultdict(set)
    oracle_names: dict[str, set[str]] = defaultdict(set)
    for p in py_paths:
        if fnmatch.fnmatchcase(p, "rust/*/tools/*.py"):
            for n in facts[p].imports:
                leaf = lookup.leaf(n)
                if leaf in all_mods:
                    oracle_sets[all_mods[leaf]].add(p)
            for pair in facts[p].used_names:
                mod, _, name = pair.partition(":")
                if mod in all_mods:
                    oracle_names[all_mods[mod]].add(name)
    for p in rust_hits:
        for leaf in _rust_python_imports(text(p) or "", lookup):
            if leaf in all_mods:
                oracle_sets[all_mods[leaf]].add(p)
        for mod, name in _rust_python_names(text(p) or "", all_mods):
            oracle_names[all_mods[mod]].add(name)

    # Files that run a long-lived loop, and the files they call into.
    daemons = {
        p: sorted(
            {all_mods[m] for n in facts[p].imports if (m := lookup.leaf(n)) in all_mods} - {p}
        )
        for p in py_paths
        if facts[p].daemon_loop and not p.startswith(("tests/", "scripts/", "rust/", "kernel/"))
    }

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
            hit = rust_hits[p]
            if "tests" in PurePosixPath(p).parts or not hit.production:
                cls = "test"
            elif p.startswith("rust/ds-golden/"):
                cls = "tooling"
            else:
                cls = "shipped"
            row.update(
                {
                    "class": cls,
                    "rule": "R1 Rust code that starts a Python interpreter or calls a helper that does",
                    "via": hit.via,
                }
            )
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
                    t
                    for t in targets
                    if t.endswith(PY_SUFFIXES) and "/" in t and t not in tracked_set
                )
            )
        surf = surface_of(p)
        if kind == "rust-spawns-python" and row["class"] == "shipped":
            # Shipped Rust that starts Python is the user's project tests (named below) or a decision
            # nobody has made: never a parity test, whatever directory it sits in.
            surf = surf if surf == "user-project-python" else None
        row["surface"] = surf if surf else "unclassified"
        rows.append(row)

    return {
        "schema": SCHEMA,
        "rows": rows,
        "crates": sorted(workspace_crates(repo_root, overlay)),
        "parity": crates.parity,
        "cutover": _cutover(repo_root, overlay),
        "partial": _partial_markers(rows, crates, facts, text, daemons),
        "oracle_names": {k: sorted(v) for k, v in oracle_names.items()},
        "registered_only": registered_only,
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


#: ``(rule, disposition, what decides it)``. The first rule that matches a test decides. The docstring
#: of this module and the plan's table are written from this list.
DISPOSITION_RULES: list[tuple[str, str, str]] = [
    (
        "D1",
        "retire",
        "a support file of the Python suite: a conftest, helper, factory or fixture module",
    ),
    ("D2", "retire", "its subject is tooling: a gate, a CI script or a golden recorder"),
    (
        "D3",
        "freeze",
        "its subject is a shipped module that an oracle executes: a golden recorder or a Rust "
        "parity test imports it, so the module's behaviour is already recorded from live Python",
    ),
    (
        "D4",
        "retire",
        "it has no subject and reads the repository's documents, manifests or data files, or runs "
        "pytest itself: it guards a file or the Python test machinery, not a Python behaviour, and "
        "the gate set carries the file's check",
    ),
    (
        "D5",
        "port",
        "its subject is a shipped module that nothing executes as an oracle: the behaviour has "
        "to exist after the removal, whatever a crate's README says about the module",
    ),
    (
        "D6",
        "port",
        "no subject (or a module it only uses for setup) and no repository file read: presumed to guard behaviour that survives until "
        "a reviewer shows otherwise",
    ),
]


def _repo_data_index(tracked: set[str]) -> tuple[set[str], set[str], set[str]]:
    """``(files, suffixes, directories)`` of the tracked non-Python files: the full paths, every trailing
    part of a path with two or more components, and every directory with two or more components."""
    files = {p for p in tracked if not p.endswith(PY_SUFFIXES)}
    suffixes: set[str] = set()
    dirs: set[str] = set()
    for p in files:
        parts = p.split("/")
        suffixes.update("/".join(parts[i:]) for i in range(len(parts) - 1))
        dirs.update("/".join(parts[:j]) for j in range(2, len(parts)))
    return files, suffixes, dirs


def reads_repository_data(facts: Facts, index: tuple[set[str], set[str], set[str]]) -> bool:
    """Whether a test names a tracked document or data file, or a directory of them, in a string or in a
    path it builds, or walks the tracked tree with ``git ls-files``."""
    files, suffixes, dirs = index
    if "ls-files" in facts.strings:
        return True
    for c in (*facts.strings, *facts.paths):
        c = c.replace("\\", "/").strip("/")
        if c in files or c in suffixes or c in dirs:
            return True
    return False


def assign_dispositions(
    inv: dict[str, Any], texts: dict[str, str], tracked: set[str] | None = None
) -> None:
    """Resolve each test's subject module to its file and apply ``DISPOSITION_RULES``, test by test."""
    rows: list[dict[str, Any]] = inv["rows"]
    by_mod = {
        module_name(r["path"]): r for r in rows if r["kind"] == "python" and r["class"] != "test"
    }
    index = _repo_data_index(tracked if tracked is not None else {r["path"] for r in rows})
    for r in rows:
        if r["class"] != "test" or r["kind"] != "python":
            continue
        subj = by_mod.get(r.pop("subject_module", ""))
        r["subject"] = subj["path"] if subj else ""
        r["surface"] = subj["surface"] if subj else "tests"
        facts = file_facts(texts.get(r["path"], ""), module_name(r["path"]), False)
        # A module the test only sets something up with (a database bootstrapped for the assertions
        # about something else) is not what the test is about: it has no subject, and the behaviour
        # under test is whatever its assertions are really about.
        if subj and not _is_subject_of(r, subj, facts):
            subj, r["subject"], r["surface"] = None, "", "tests"
        if _support_file(r["path"]):
            rule = "D1"
        elif subj and subj["class"] == "tooling":
            rule = "D2"
        elif subj and subj["class"] == "shipped" and _oracle_runs_what_it_uses(subj, facts, inv):
            rule = "D3"
        elif (not subj or subj["path"].endswith("__init__.py")) and (
            reads_repository_data(facts, index) or guards_test_machinery(facts)
        ):
            rule = "D4"
        elif subj:
            rule = "D5"
        else:
            rule = "D6"
        disposition = next(d for key, d, _ in DISPOSITION_RULES if key == rule)
        r["disposition"], r["disposition_rule"] = disposition, f"{rule} {_rule_title(rule)}"


def _is_subject_of(test: dict[str, Any], subj: dict[str, Any], facts: Facts) -> bool:
    """Whether the test is about ``subj``: its name or docstring names the module, or an assertion of
    the test is about something the module provides. Importing it, or calling it to build a fixture,
    is not enough."""
    module = module_name(subj["path"])
    stem = PurePosixPath(subj["path"]).stem
    if stem == "__init__":
        stem = module.rpartition(".")[2]
    test_stem = "_" + PurePosixPath(test["path"]).stem.removeprefix("test_") + "_"
    if f"_{stem}_" in test_stem:
        return True
    doc = facts.docstring
    if len(stem) > 3 and (re.search(rf"\b{re.escape(stem)}\b", doc) or module in doc):
        return True
    return any(pair.partition(":")[0] == module for pair in facts.asserted_names)


def guards_test_machinery(facts: Facts) -> bool:
    """A test that runs pytest itself (``[sys.executable, "-m", "pytest", ...]``) guards how the Python
    suite is collected and cleaned up: it goes with the suite."""
    return "pytest" in facts.modules_run


def _oracle_runs_what_it_uses(subj: dict[str, Any], facts: Facts, inv: dict[str, Any]) -> bool:
    """Whether an oracle executes something of the subject that this test is about: a name the test's
    assertions take from the module (or, when the test is about the module by its name, any name it
    takes) that a golden recorder or a Rust test's embedded Python also takes."""
    if not subj.get("oracle"):
        return False
    module = module_name(subj["path"])
    wanted = set(inv.get("oracle_names", {}).get(subj["path"], ()))

    def of(pairs: frozenset[str]) -> set[str]:
        return {p.partition(":")[2] for p in pairs if p.partition(":")[0] == module}

    return bool(wanted & (of(facts.asserted_names) or of(facts.used_names)))


def _rule_title(rule: str) -> str:
    return {
        "D1": "support file of the Python suite",
        "D2": "subject is tooling",
        "D3": "subject is executed as an oracle",
        "D4": "guards repository documents, data or the test machinery",
        "D5": "shipped subject, nothing executes it as an oracle",
        "D6": "no subject found",
    }[rule]


_SIDECAR = re.compile(r"\bds-rs\b|\bDS_RS_BIN\b")


def _partial_markers(
    rows: list[dict[str, Any]],
    crates: CrateTable,
    facts: dict[str, Facts],
    text: Any,
    daemons: dict[str, list[str]],
) -> dict[str, list[str]]:
    """Per surface, what a crate named for it does not cover, read from ``rust/README.md`` and the code.

    * a crate with no Python reference that was built for a file of the surface is a sidecar the
      harness starts as ``ds-rs``, not a port of it;
    * a file that runs a long-lived loop (a ``while`` that sleeps, in a file that handles signals) and
      that no crate names has no Rust daemon, and neither has the surface of any file it calls into;
    * a crate whose reference cell says "in part" carries the surface in part."""
    out: dict[str, list[str]] = defaultdict(list)
    by_path = {r["path"]: r for r in rows}
    for crate, files in sorted(crates.companions.items()):
        for sid in sorted({by_path[f]["surface"] for f in files if f in by_path}):
            callers = sorted(
                PurePosixPath(r["path"]).stem
                for r in rows
                if r["surface"] == sid
                and r["kind"] == "python"
                and r["class"] == "shipped"
                and _SIDECAR.search(text(r["path"]) or "")
            )
            if callers:
                ported = sorted(PurePosixPath(f).stem for f in crates.refs.get(crate, ()))
                scope = (
                    f"it ports only {', '.join(ported)}; the rest of it"
                    if ported
                    else "it ports no Python function"
                )
                out[sid].append(
                    f"{crate} is a sidecar, not a port ({scope} has no Python reference in its README "
                    f"row); the harness starts it as `ds-rs` from {', '.join(callers)}"
                )
    for path, callees in sorted(daemons.items()):
        row = by_path.get(path)
        if not row or row["class"] != "shipped" or row.get("rust"):
            continue
        out[row["surface"]].append(f"`{path}` is a daemon loop that no crate names")
        for callee in callees:
            target = by_path.get(callee)
            if target and target["surface"] != row["surface"]:
                out[target["surface"]].append(
                    f"no Rust daemon loop: the loop that calls it, `{path}`, is named by no crate"
                )
    for sid in {r["surface"] for r in rows}:
        named = {c for r in rows if r["surface"] == sid for c in r.get("rust", [])}
        named |= set(DECLARED_CRATES.get(sid, ())[:1])
        for crate in sorted(named & crates.in_part):
            out[sid].append(f"{crate} carries it in part (rust/README.md)")
    return {k: sorted(set(v)) for k, v in sorted(out.items())}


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
    assign_dispositions(inv, texts, set(files))
    inv["gates"] = prepush_gates(repo_root) if overlay is None else []
    return inv


# ---------------------------------------------------------------------------------------------------
# Surfaces: replacement or "none yet"
# ---------------------------------------------------------------------------------------------------


def surface_table(inv: dict[str, Any]) -> list[dict[str, Any]]:
    """One entry per surface that holds a non-test row. A surface with shipped Python names its Rust
    replacement (the crates whose README row names its files, or a declared one) or ``none yet``, says
    how much of it a crate names (``named``: all, some, none) and what a named crate leaves out
    (``partial``: sidecars, entry points with no Rust counterpart, crates carried in part)."""
    by_surface: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in inv["rows"]:
        if r["class"] != "test":
            by_surface[r["surface"]].append(r)
    titles = {sid: title for sid, title, _ in SURFACES}
    markers = inv.get("partial", {})
    out = []
    for sid in SURFACE_IDS:
        rows = by_surface.get(sid)
        if not rows:
            continue
        shipped = [r for r in rows if r["class"] == "shipped"]
        shipped_py = [r for r in shipped if r["kind"] == "python"]
        crates = sorted(
            {c for r in shipped for c in r.get("rust", [])} | set(DECLARED_CRATES.get(sid, ())[:1])
        )
        if not shipped:
            replacement = "n/a: tooling"
        elif all(r["kind"] == "rust-spawns-python" for r in shipped):
            replacement = "n/a: Rust code, the Python it starts is not Dream Studio's"
        else:
            replacement = ", ".join(crates) if crates else "none yet"
        named = sum(1 for r in shipped_py if r.get("rust"))
        out.append(
            {
                "surface": sid,
                "title": titles[sid],
                "shipped_files": len(shipped),
                "tooling_files": len(rows) - len(shipped),
                "replacement": replacement,
                "crates": crates if shipped else [],
                "named": (
                    "n/a"
                    if not shipped_py
                    else "all" if named == len(shipped_py) else "some" if named else "none"
                ),
                "partial": markers.get(sid, []) if shipped else [],
                "designed": DESIGNED_NOT_BUILT.get(sid, "") if shipped else "",
            }
        )
    return out


# ---------------------------------------------------------------------------------------------------
# The committed file
# ---------------------------------------------------------------------------------------------------


def shard_key(path: str) -> str:
    """The shard a file's row is committed in: its top-level directory, and for ``tests``, ``core`` and
    ``rust`` (where most of the files are) the directory below it. Two changes in different directories
    write different shards, so two pull requests that touch different places do not conflict."""
    parts = PurePosixPath(path).parts
    if len(parts) == 1:
        return "_root"
    if parts[0] in ("tests", "core", "rust") and len(parts) > 2:
        return f"{parts[0]}.{parts[1]}"
    return parts[0]


def shard_file(key: str) -> str:
    return f"{SHARD_DIR}/{re.sub(r'^[.]', 'dot-', key)}.jsonl"


def dumps_shards(inv: dict[str, Any]) -> dict[str, str]:
    """``{shard file: text}``. A shard is JSON lines: a header, then one row per line, sorted by path.
    No line carries a count or a neighbour's name, so a row added in one place edits one line."""
    by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in inv["rows"]:
        by_key[shard_key(r["path"])].append(r)
    out = {}
    for key, rows in sorted(by_key.items()):
        head = {
            "generated_by": "py -m core.gates.python_inventory --write",
            "schema": inv["schema"],
            "shard": key,
        }
        lines = [json.dumps(head, sort_keys=True)]
        lines += [json.dumps(r, sort_keys=True) for r in sorted(rows, key=lambda r: r["path"])]
        out[shard_file(key)] = "\n".join(lines) + "\n"
    return out


def read_shards(repo_root: Path) -> dict[str, str]:
    """The committed shard files, ``{file: text}`` (line endings normalised)."""
    root = repo_root / SHARD_DIR
    if not root.is_dir():
        return {}
    return {
        f"{SHARD_DIR}/{p.name}": p.read_text(encoding="utf-8").replace("\r\n", "\n")
        for p in sorted(root.glob("*.jsonl"))
    }


def committed_rows(repo_root: Path = REPO_ROOT) -> list[dict[str, Any]]:
    """Every committed row, sorted by path."""
    rows = [
        json.loads(line)
        for text in read_shards(repo_root).values()
        for line in text.splitlines()[1:]
        if line.strip()
    ]
    return sorted(rows, key=lambda r: r["path"])


def _paths_of(text: dict[str, str]) -> dict[str, str]:
    return {
        json.loads(line)["path"]: line
        for t in text.values()
        for line in t.splitlines()[1:]
        if line.strip()
    }


def _listed(paths: list[str], limit: int = 12) -> str:
    shown = ", ".join(paths[:limit])
    return shown + (f", and {len(paths) - limit} more" if len(paths) > limit else "")


def shard_problems(committed: dict[str, str], fresh: dict[str, str]) -> list[str]:
    """What differs between the committed shards and a fresh run, by path: added, removed, changed."""
    if committed == fresh:
        return []
    old, new = _paths_of(committed), _paths_of(fresh)
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    changed = sorted(p for p in set(old) & set(new) if old[p] != new[p])
    parts = [
        f"{label}: {_listed(paths)}"
        for label, paths in (("added", added), ("removed", removed), ("changed", changed))
        if paths
    ]
    if not parts:
        files = sorted(
            set(committed) ^ set(fresh) | {f for f in committed if committed[f] != fresh.get(f)}
        )
        parts = [f"formatting of {_listed(files)}"]
    return [
        f"{SHARD_DIR} is stale ({'; '.join(parts)}); run `py -m core.gates.python_inventory --write` "
        "and commit the shards"
    ]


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
    out.extend(_registration_problems(inv, repo_root))
    return out


def _launch_evidence_problem(path: str) -> str | None:
    """Why ``path`` cannot be the evidence of a launch, or None. A document describes a launch, a
    test checks one and a data file lists one; none of them starts anything."""
    posix = PurePosixPath(path)
    name = posix.name
    if posix.parts[0] == "docs" or posix.suffix in _PROSE_SUFFIXES:
        return "prose, not a launcher"
    if (
        "tests" in posix.parts
        or name.startswith("test_")
        or name.endswith(("_test.py", "_tests.py"))
        or name == "conftest.py"
    ):
        return "a test, not a launcher"
    if posix.suffix in _WORKFLOW_SUFFIXES:
        return None if path.startswith(".github/workflows/") else "data, not a launcher"
    if posix.suffix not in _LAUNCHER_SUFFIXES:
        return "data, not a launcher"
    return None


def _registration_problems(inv: dict[str, Any], repo_root: Path) -> list[str]:
    """A registration is not a launch: a module the registries alone keep alive must name, in
    ``LAUNCHED_ELSEWHERE``, a source file that carries the launch."""
    out: list[str] = []
    alone = set(inv.get("registered_only", ()))
    for mod in sorted(alone):
        where = LAUNCHED_ELSEWHERE.get(mod)
        if where is None:
            out.append(
                f"{mod} is reached only because USER_ENTRY_ROOTS or TOOLING_ENTRY_ROOTS lists it: "
                "something must start it (a launcher, a workflow, a gate, a test named for it), or it "
                "is dead and goes with its tests; a registration alone is not a launch"
            )
            continue
        path, needle = where
        text = _read(repo_root, path, None)
        kind = _launch_evidence_problem(path)
        if kind is not None:
            out.append(f"{mod}: its launch is named in {path}, which is {kind}")
        elif text is None:
            out.append(f"{mod}: LAUNCHED_ELSEWHERE names {path}, which is not a file")
        elif needle not in text:
            out.append(f"{mod}: {path} no longer contains {needle!r}, so nothing there starts it")
    out.extend(
        f"LAUNCHED_ELSEWHERE names {mod}, which no registry lists: remove it"
        for mod in sorted(
            set(LAUNCHED_ELSEWHERE) - set(USER_ENTRY_ROOTS) - set(TOOLING_ENTRY_ROOTS)
        )
    )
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
    from core.gates import python_inventory_plan as plan

    try:
        refuse_unmerged(repo_root)
    except UnmergedIndex as e:
        return [str(e)]
    inv = full(repo_root)
    found = problems_in(inv, repo_root)
    found.extend(shard_problems(read_shards(repo_root), dumps_shards(inv)))
    found.extend(plan.plan_problems(repo_root, inv))
    found.extend(plan.dependency_problems(inv, repo_root))
    return found


def write(repo_root: Path = REPO_ROOT) -> list[str]:
    """Rewrite the shards and the plan's blocks; the files touched."""
    from core.gates import python_inventory_plan as plan

    refuse_unmerged(repo_root)
    inv = full(repo_root)
    touched = []
    fresh = dumps_shards(inv)
    old = read_shards(repo_root)
    for name, text in fresh.items():
        if old.get(name) != text:
            path = repo_root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode("utf-8"))
            touched.append(name)
    for name in sorted(set(old) - set(fresh)):
        (repo_root / name).unlink()
        touched.append(name)
    if plan.write_plan(repo_root, inv):
        touched.append(PLAN)
    return touched


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="rewrite the shards and the plan tables")
    mode.add_argument(
        "--report",
        action="store_true",
        dest="show",
        help="print the figures the plan does not carry: counts, lines, effort per step",
    )
    args = ap.parse_args(argv)
    sys.path.insert(0, str(REPO_ROOT))
    if args.show:
        from core.gates import python_inventory_plan as plan

        print(plan.headline(full(), REPO_ROOT))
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
