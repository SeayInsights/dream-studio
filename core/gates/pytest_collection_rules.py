"""What pytest's own configuration lets a DIRECTORY run collect, read without running pytest.

`core/gates/pytest_node_resolver.py` answers "would pytest collect this node id". Finding the
test in the file answers a smaller question: pytest given the file by name collects things a
directory run never reaches, because a directory run applies exclusions an explicit file
argument bypasses. CI and developers run directories. A rule enforced only by a test the
directory run skips is enforced by nothing, so the resolver needs the exclusions too, and
they live in three places this module reads:

  * the repo's pytest config (`pytest.toml`, `.pytest.toml`, `pytest.ini`, `.pytest.ini`,
    `pyproject.toml`, `tox.ini`, `setup.cfg`, in pytest's order of precedence): the three name
    patterns, `testpaths`, `norecursedirs` (pytest's default set when the repo names none),
    `collect_imported_tests`, the `--ignore`, `--ignore-glob` and `--deselect` options in
    `addopts`, and a bare path in `addopts`, which is an argument and replaces `testpaths`;
  * `conftest.py` files, read with `ast` and never imported: `collect_ignore` and
    `collect_ignore_glob`, where only the NEAREST conftest that defines the name is read, as
    pytest reads it, so a sub-directory conftest masks its parent's list;
  * pytest's built-in exclusions: `__pycache__` and a virtualenv root.

WHAT IS EVALUATED AND WHAT IS REFUSED. A conftest list is evaluated only in the literal forms
that can be read without running anything: a top-level assignment of a list or tuple of string
constants, `+=` a literal, and `.append('x')` / `.extend([...])` at the top level. Anything
else that touches the name (a conditional assignment, `os.path.join`, a comprehension, an
import) is `Unevaluable`, and a reference under that conftest fails saying so. Accepting it
would be accepting on doubt, the fail-open this gate exists to remove. The same refusal applies
to a conftest that defines a hook which changes what is collected (`pytest_collect_file` and its
relatives), names `pytest_plugins`, reaches for `config.pluginmanager`, or assigns to
`config.option` or calls `addinivalue_line` on a collection setting: the resolver models pytest's
stock collection, and answering for a different one would be a guess. A conftest that always
raises when pytest loads it (a top-level `raise`, `sys.exit`, a false `assert`) collects nothing
from anything under it, and says so.

EVERYTHING IS JUDGED AS A LINUX CHECKOUT WOULD: patterns match case-sensitively with `/`
separators on every platform. pytest's own matcher folds case on Windows, so a Windows push
could pass a path that fails the Linux CI that follows it.

NOT MODELLED, deliberately: `PYTEST_ADDOPTS` and command-line options (they belong to one
developer's shell; the repo's own `addopts` is what every run shares), plugins installed in the
environment, `-k` / `-m` / `--noconftest` / `--confcutdir` / `--pyargs` / `--import-mode` /
`--rootdir` / `-p <plugin>` and a node id in `addopts` (each changes collection in a way that
needs evaluating marks or importing, or a different rootdir, so a repo that sets one gets a
configuration error rather than a guess), a `setup.cfg` with a `[pytest]` section (pytest refuses
it, and so does this), and a `collect_ignore` assigned through `globals()` or `setattr`.

ONE `-m` IS EVALUATED: `-m "not <mark>"`, the declarative way to keep a class of tests out of a
default run (`install_check`: facts about one machine). `CollectionRules.deselected_marks` names
the mark and the node resolver applies it to the marks it can see on a node (a decorator, an
enclosing class, a module `pytestmark`, a same-module helper that applies the mark). Every other
marker expression is still a configuration error, and so is a conftest hook that does the same
job imperatively -- which is why the repo says it in addopts and not in `conftest.py`.
"""

from __future__ import annotations

import ast
import configparser
import fnmatch
import glob
import os
import re
import shlex
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any

DEFAULT_FILES = ("test_*.py", "*_test.py")
DEFAULT_CLASSES = ("Test",)
DEFAULT_FUNCTIONS = ("test",)

#: pytest's own default for `norecursedirs` (9.0.x). Copied so the gate does not import pytest;
#: tests/unit/test_pytest_collection_rules.py pins the copy to the installed pytest.
DEFAULT_NORECURSEDIRS = (
    "*.egg",
    ".*",
    "_darcs",
    "build",
    "CVS",
    "dist",
    "node_modules",
    "venv",
    "{arch}",
)

#: Hooks that decide which files and items exist. A conftest defining one is a different
#: collector from the one this module models.
COLLECTION_HOOKS = frozenset(
    {
        "pytest_collect_file",
        "pytest_pycollect_makeitem",
        "pytest_ignore_collect",
        "pytest_collection_modifyitems",
        "pytest_collect_directory",
        "pytest_collection",
        "pytest_make_collect_report",
        "pytest_sessionstart",
        "pytest_addoption",
        "pytest_cmdline_main",
        "pytest_cmdline_parse",
        "pytest_load_initial_conftests",
    }
)

#: ini options a conftest could change while pytest is configuring
_COLLECTION_INI = frozenset(
    {"norecursedirs", "testpaths", "python_files", "python_classes", "python_functions"}
)

_CONFTEST_LISTS = ("collect_ignore", "collect_ignore_glob")

#: Calls on `config.pluginmanager` that add hooks the resolver cannot see. Reading from it
#: (`get_plugin`) is not one.
_PLUGIN_REGISTRATION = frozenset({"register", "import_plugin", "consider_module"})

#: `addopts` options that change what is collected in a way that cannot be evaluated from
#: source. Each takes a value except those in _FLAG_ONLY.
_UNMODELLED_OPTIONS = frozenset(
    {
        "-k",
        "-m",
        "--noconftest",
        "--confcutdir",
        "--pyargs",
        "--import-mode",
        "--rootdir",
        "--lf",
        "--last-failed",
        "--sw",
        "--stepwise",
    }
)
_FLAG_ONLY = frozenset({"--noconftest", "--pyargs"})

_CONFIG_FILES = (
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
)


class CollectionConfigError(ValueError):
    """The repo's pytest config exists and cannot be read, or asks for something this gate
    cannot evaluate. Falling back to pytest's defaults would judge names by rules the repo
    does not use, so it is an error, not a shrug."""


@dataclass(frozen=True)
class Unevaluable:
    """A conftest value the gate refuses to guess at."""

    why: str


# --------------------------------------------------------------------------
# Reading the config
# --------------------------------------------------------------------------


def _read_ini(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(path, encoding="utf-8")
    except (configparser.Error, OSError, UnicodeDecodeError) as exc:
        raise CollectionConfigError(f"cannot read pytest config {path.name}: {exc}") from exc
    return parser


def _options_from(path: Path) -> dict[str, Any] | None:
    """The pytest options in one config file, or None when the file holds none (pytest then
    looks at the next file, exactly as it does)."""
    if path.suffix == ".toml":
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError) as exc:
            raise CollectionConfigError(f"cannot read pytest config {path.name}: {exc}") from exc
        if path.name in ("pytest.toml", ".pytest.toml"):
            table = data.get("pytest", {})
            return dict(table) if isinstance(table, dict) else {}
        tool = data.get("tool", {}).get("pytest", {})
        if not isinstance(tool, dict):
            return None
        native = {k: v for k, v in tool.items() if k != "ini_options"}
        legacy = tool.get("ini_options")
        if native and legacy:
            raise CollectionConfigError(
                f"cannot read pytest config {path.name}: both [tool.pytest] and "
                "[tool.pytest.ini_options] are present, which pytest refuses"
            )
        if native:
            return native
        return dict(legacy) if isinstance(legacy, dict) else None

    parser = _read_ini(path)
    if (
        path.name == "setup.cfg"
        and parser.has_section("pytest")
        and not parser.has_section("tool:pytest")
    ):
        raise CollectionConfigError(
            "cannot read pytest config setup.cfg: it has a [pytest] section, which pytest "
            "refuses (the section is [tool:pytest])"
        )
    if path.name in ("pytest.ini", ".pytest.ini"):  # always the source, even when empty
        return dict(parser["pytest"]) if parser.has_section("pytest") else {}
    section = "tool:pytest" if path.name == "setup.cfg" else "pytest"
    return dict(parser[section]) if parser.has_section(section) else None


def _options(root: Path) -> tuple[str, dict[str, Any]]:
    for name in _CONFIG_FILES:
        path = root / name
        if path.is_file():
            options = _options_from(path)
            if options is not None:
                return name, options
    return "", {}


def _args(options: dict[str, Any], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """An ini option of pytest's `args` type: a list, or a string split the way a shell does."""
    value = options.get(key)
    if value is None:  # absent: the default. Present and empty is an empty list, not the default.
        return default
    if isinstance(value, (list, tuple)):
        return tuple(str(v) for v in value)
    try:
        return tuple(shlex.split(str(value)))
    except ValueError as exc:
        raise CollectionConfigError(f"cannot read pytest config option {key}: {exc}") from exc


def _flag(options: dict[str, Any], key: str, default: bool) -> bool:
    value = options.get(key)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("y", "yes", "t", "true", "on", "1"):
        return True
    if text in ("n", "no", "f", "false", "off", "0"):
        return False
    raise CollectionConfigError(f"cannot read pytest config option {key}: {value!r} is not a bool")


@dataclass
class _Addopts:
    ignore: tuple[str, ...] = ()
    ignore_glob: tuple[str, ...] = ()
    deselect: tuple[str, ...] = ()
    collect_in_virtualenv: bool = False
    paths: tuple[str, ...] = ()
    #: The mark a `-m "not <mark>"` in addopts keeps out of a default run. pytest takes the LAST
    #: `-m`, so this is the last one read.
    deselected_marks: tuple[str, ...] = ()


#: The one marker expression the gate can evaluate: "not" and a single mark name. Anything
#: richer (`and`, `or`, parentheses, a bare mark that SELECTS) needs the mark expression
#: language and stays refused.
_NOT_MARK = re.compile(r"not\s+([A-Za-z_][A-Za-z0-9_]*)")


#: Options pytest reads a separate value for. Their value must not be mistaken for a path.
_VALUE_OPTIONS = frozenset(
    {
        "-W",
        "-o",
        "-c",
        "-n",
        "-r",
        "--tb",
        "--durations",
        "--durations-min",
        "--maxfail",
        "--override-ini",
        "--config-file",
        "--junitxml",
        "--junit-xml",
        "--log-level",
        "--log-cli-level",
        "--basetemp",
        "--capture",
        "--color",
        "--show-capture",
        "--numprocesses",
        "--dist",
        "--cov",
        "--cov-report",
        "--timeout",
        "--asyncio-mode",
    }
)


def _parse_addopts(tokens: tuple[str, ...], source: str, root: Path | None = None) -> _Addopts:
    found: dict[str, list[str]] = {"--ignore": [], "--ignore-glob": [], "--deselect": []}
    parsed = _Addopts()
    paths: list[str] = []
    index = 0

    def refuse(token: str) -> CollectionConfigError:
        return CollectionConfigError(
            f"addopts in {source} contains `{token}`, which changes what pytest collects in a "
            "way this gate cannot evaluate from source; it will not guess"
        )

    while index < len(tokens):
        token = tokens[index]
        name, equals, attached = token.partition("=") if token.startswith("--") else (token, "", "")
        if name in found:
            if equals:
                found[name].append(attached)
            elif index + 1 < len(tokens):
                index += 1
                found[name].append(tokens[index])
            else:
                raise CollectionConfigError(f"addopts in {source} has `{token}` with no value")
        elif token == "--collect-in-virtualenv":
            parsed.collect_in_virtualenv = True
        elif (
            token == "-m"
            and index + 1 < len(tokens)
            and (excluded := _NOT_MARK.fullmatch(tokens[index + 1].strip()))
        ):
            parsed.deselected_marks = (excluded.group(1),)
            index += 1
        elif name in _UNMODELLED_OPTIONS:
            raise refuse(name)
        elif not token.startswith("--") and token[:2] in ("-k", "-m") and len(token) > 2:
            raise refuse(token[:2])  # `-kexpr` / `-mexpr`, the attached form
        elif token == "-p" or (token.startswith("-p") and not token.startswith("--")):
            plugin = tokens[index + 1] if token == "-p" and index + 1 < len(tokens) else token[2:]
            if token == "-p":
                index += 1
            if not plugin.startswith("no:"):
                raise refuse("-p " + plugin)
        elif token in _VALUE_OPTIONS or (name in _VALUE_OPTIONS and not equals):
            index += 1  # a separate value (`--tb short`): not a path
        elif not token.startswith("-"):
            # a bare word is a path pytest is run on (which replaces testpaths) or the value of an
            # option this does not know; it is a path when it names something in the repository
            if "::" in token:
                raise refuse(token)
            if root is not None and (root / token).exists():
                paths.append(token)
        index += 1
    parsed.paths = tuple(paths)
    parsed.ignore = tuple(found["--ignore"])
    parsed.ignore_glob = tuple(found["--ignore-glob"])
    parsed.deselect = tuple(found["--deselect"])
    return parsed


# --------------------------------------------------------------------------
# pytest's own matching rules
# --------------------------------------------------------------------------


def fnmatch_ex(pattern: str, path: str | os.PathLike[str]) -> bool:
    """pytest's `fnmatch_ex`: a pattern with no separator matches the final name, one with a
    separator matches the whole path (with `*/` put in front when the pattern is relative).

    Judged as a POSIX checkout would, whatever platform this runs on: separators are `/` and
    case matters. pytest's own matcher folds case on Windows, so `tests/Test_c.py` matches
    `test_*.py` there and not on Linux, which is where CI runs; a gate that passed on the first
    and failed on the second would be a push that goes red after the fact."""
    path = PurePath(path)
    pattern = pattern.replace("\\", "/")
    if "/" not in pattern:
        name = path.name
    else:
        name = path.as_posix()
        if path.is_absolute() and not pattern.startswith("/") and pattern[1:2] != ":":
            pattern = f"*/{pattern}"
    return fnmatch.fnmatchcase(name, pattern)


def _absolute(base: Path, value: str) -> Path:
    return Path(os.path.abspath(base / value.replace("/", os.sep)))


def _same_path(a: Path, b: Path) -> bool:
    """Paths are equal as a POSIX checkout sees them: separators folded, case kept."""
    return a.as_posix() == b.as_posix()


# --------------------------------------------------------------------------
# conftest.py, read without importing
# --------------------------------------------------------------------------


def _literal_strings(node: ast.expr) -> list[str] | None:
    if isinstance(node, (ast.List, ast.Tuple)) and all(
        isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts
    ):
        return [e.value for e in node.elts]  # type: ignore[attr-defined]
    return None


def _named(node: ast.expr | None, names: tuple[str, ...]) -> str | None:
    return node.id if isinstance(node, ast.Name) and node.id in names else None


def _apply_literal_form(
    stmt: ast.stmt, names: tuple[str, ...], values: dict[str, list[str] | Unevaluable]
) -> bool:
    """Apply one top-level statement when it is a form that can be read. False when it is not."""
    where = f"line {stmt.lineno}"
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        name = _named(stmt.targets[0], names)
        value: ast.expr | None = stmt.value
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        name = _named(stmt.target, names)
        value = stmt.value
    else:
        name, value = None, None
    if name is not None and value is not None:
        literal = _literal_strings(value)
        values[name] = (
            literal
            if literal is not None
            else Unevaluable(f"{where}: `{name}` is not a literal list of strings")
        )
        return True

    if isinstance(stmt, ast.AugAssign) and isinstance(stmt.op, ast.Add):
        name = _named(stmt.target, names)
        if name is not None:
            literal = _literal_strings(stmt.value)
            current = values.get(name)
            if isinstance(current, list) and literal is not None:
                values[name] = [*current, *literal]
            else:
                values[name] = Unevaluable(f"{where}: `{name} +=` is not a literal onto a literal")
            return True

    call = stmt.value if isinstance(stmt, ast.Expr) else None
    if (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr in ("append", "extend")
        and _named(call.func.value, names)
        and len(call.args) == 1
        and not call.keywords
    ):
        name = call.func.value.id  # type: ignore[attr-defined]
        arg = call.args[0]
        if call.func.attr == "append":
            literal = (
                [arg.value]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                else None
            )
        else:
            literal = _literal_strings(arg)
        current = values.get(name)
        if isinstance(current, list) and literal is not None:
            values[name] = [*current, *literal]
        else:
            values[name] = Unevaluable(
                f"{where}: `{name}.{call.func.attr}` is not a literal onto a literal"
            )
        return True
    return False


def _mention(stmt: ast.stmt, names: tuple[str, ...]) -> str | None:
    for node in ast.walk(stmt):
        candidates: list[str] = []
        if isinstance(node, ast.Name):
            candidates = [node.id]
        elif isinstance(node, ast.alias):
            candidates = [node.name, node.asname or ""]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            candidates = [node.name]
        elif isinstance(node, ast.arg):
            candidates = [node.arg]
        for candidate in candidates:
            if candidate in names:
                return candidate
    return None


def string_lists(tree: ast.Module, names: tuple[str, ...]) -> dict[str, list[str] | Unevaluable]:
    """The value of each named module-level list of strings, evaluated only where it can be
    read statically. A name absent from the result is not defined at all; one that maps to
    `Unevaluable` is defined in a form this refuses to guess at."""
    values: dict[str, list[str] | Unevaluable] = {}
    for stmt in tree.body:
        if _apply_literal_form(stmt, names, values):
            continue
        touched = _mention(stmt, names)
        if touched is not None:
            values[touched] = Unevaluable(
                f"line {stmt.lineno}: `{touched}` is used in a form that is not a plain "
                "top-level literal"
            )
    return values


def collection_hook_problem(tree: ast.Module) -> str | None:
    """Why a conftest's source changes collection in a way the resolver does not model."""
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in COLLECTION_HOOKS
        ):
            return f"defines `{node.name}`"
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            if node.id in COLLECTION_HOOKS:
                return f"assigns `{node.id}`"
            if node.id == "pytest_plugins":
                return "sets `pytest_plugins`"
        if isinstance(node, ast.alias) and (node.asname or node.name) in COLLECTION_HOOKS:
            return f"imports `{node.asname or node.name}`"
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _PLUGIN_REGISTRATION
            and "pluginmanager" in ast.unparse(node.func)
        ):
            return f"registers a plugin through `{ast.unparse(node.func)}` (`pluginmanager`)"
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(".option" in ast.unparse(target) for target in targets):
                return "assigns to `config.option`, which can change what is collected"
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "addinivalue_line"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value in _COLLECTION_INI
        ):
            return f"changes `{node.args[0].value}` through `addinivalue_line`"
    return None


def conftest_raise_problem(tree: ast.Module) -> str | None:
    """A top-level statement of a conftest that always raises: pytest then fails to load it and
    collects nothing from anything under it."""
    for stmt in tree.body:
        if isinstance(stmt, ast.Raise):
            return "always raises when pytest loads it"
        if (
            isinstance(stmt, ast.Assert)
            and isinstance(stmt.test, ast.Constant)
            and not stmt.test.value
        ):
            return "always fails an assert when pytest loads it"
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            called = ast.unparse(stmt.value.func)
            if called in ("sys.exit", "exit", "quit", "pytest.exit", "pytest.fail", "pytest.skip"):
                return f"always calls `{called}` when pytest loads it"
    return None


def conftest_collection_problem(path: Path) -> str | None:
    """Why `path` (a conftest.py) cannot be trusted to leave collection alone, else None."""
    try:
        tree = ast.parse(path.read_bytes(), filename=str(path))
    except SyntaxError as exc:
        return f"does not parse (line {exc.lineno})"
    except (ValueError, UnicodeDecodeError, OSError, MemoryError, RecursionError):
        return "is not readable as python source"
    return conftest_raise_problem(tree) or collection_hook_problem(tree)


@dataclass
class _Conftest:
    path: Path
    error: str | None = None
    lists: dict[str, list[str] | Unevaluable] = field(default_factory=dict)
    hook_problem: str | None = None


# --------------------------------------------------------------------------
# The rules
# --------------------------------------------------------------------------


class CollectionRules:
    """Everything a bare `pytest` run from the repo root applies when it decides which files
    to collect. One instance per audit; conftest files are parsed once."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.config_file, options = _options(root)
        self.python_files = _args(options, "python_files", DEFAULT_FILES)
        self.python_classes = _args(options, "python_classes", DEFAULT_CLASSES)
        self.python_functions = _args(options, "python_functions", DEFAULT_FUNCTIONS)
        self.norecursedirs = _args(options, "norecursedirs", DEFAULT_NORECURSEDIRS)
        self.testpaths = _args(options, "testpaths", ())
        self.collect_imported_tests = _flag(options, "collect_imported_tests", True)
        addopts = _parse_addopts(
            _args(options, "addopts", ()), self.config_file or "pytest configuration", root
        )
        self.positional = addopts.paths
        self.ignore = addopts.ignore
        self.ignore_glob = addopts.ignore_glob
        self.deselect = addopts.deselect
        self.collect_in_virtualenv = addopts.collect_in_virtualenv
        self.deselected_marks = addopts.deselected_marks
        self._conftests: dict[Path, _Conftest | None] = {}
        self._roots: list[Path] | None = None
        self._collected: list[Path] | None = None

    # -- conftest files ---------------------------------------------------

    def _conftest(self, directory: Path) -> _Conftest | None:
        if directory not in self._conftests:
            path = directory / "conftest.py"
            found: _Conftest | None = None
            if path.is_file():
                found = _Conftest(path)
                try:
                    tree = ast.parse(path.read_bytes(), filename=str(path))
                except SyntaxError as exc:
                    found.error = f"does not parse (line {exc.lineno})"
                except (ValueError, UnicodeDecodeError, OSError, MemoryError, RecursionError):
                    found.error = "is not readable as python source"
                else:
                    found.lists = string_lists(tree, _CONFTEST_LISTS)
                    found.hook_problem = collection_hook_problem(tree)
                    found.error = conftest_raise_problem(tree)
            self._conftests[directory] = found
        return self._conftests[directory]

    def _chain(self, directory: Path) -> list[Path]:
        """`directory` and its parents up to the repo root, nearest first."""
        chain = []
        current = directory
        while current == self.root or self.root in current.parents:
            chain.append(current)
            if current == self.root:
                break
            current = current.parent
        return chain

    def _rel(self, path: Path) -> str:
        try:
            return path.relative_to(self.root).as_posix() or "."
        except ValueError:
            return str(path)

    def conftest_problem(self, path: Path) -> str | None:
        """Why a conftest above `path` makes the answer untrustworthy, else None."""
        for directory in reversed(self._chain(path.parent)):
            conftest = self._conftest(directory)
            if conftest is None:
                continue
            problem = conftest.error or conftest.hook_problem
            if problem:
                where = self._rel(conftest.path)
                scope = self._rel(directory)
                reach = "anything" if scope == "." else f"anything under {scope}/"
                if conftest.error:
                    return f"{where} {problem}, so pytest collects nothing from {reach}"
                return (
                    f"{where} {problem}, which can change what pytest collects; the resolver "
                    f"cannot evaluate it, so it cannot say pytest collects {reach}"
                )
        return None

    def _nearest(
        self, directory: Path, name: str
    ) -> tuple[_Conftest, list[str] | Unevaluable] | None:
        for candidate in self._chain(directory):
            conftest = self._conftest(candidate)
            if conftest is not None and name in conftest.lists:
                return conftest, conftest.lists[name]
        return None

    # -- the directory run ------------------------------------------------

    def roots(self) -> list[Path]:
        """Where a bare run starts: `testpaths` (globbed, as pytest does), else the repo root.
        Testpaths that match nothing make pytest fall back to the whole tree."""
        if self._roots is None:
            found: list[Path] = []
            if self.positional:  # paths in addopts are arguments, which replace testpaths
                found = [Path(os.path.abspath(self.root / p)) for p in self.positional]
            else:
                for pattern in self.testpaths:
                    for match in sorted(glob.glob(pattern, root_dir=self.root, recursive=True)):
                        found.append(Path(os.path.abspath(self.root / match)))
            self._roots = found or [self.root]
        return self._roots

    def collected_files(self) -> list[Path]:
        """Every file a bare run collects, in the order it collects them (pytest scans each
        directory's entries sorted by name, files and directories together)."""
        if self._collected is None:
            found: list[Path] = []
            for start in self.roots():
                if start.is_file():
                    found.append(start)
                    continue
                for directory, subdirs, names in os.walk(start):
                    here = Path(directory)
                    subdirs[:] = [d for d in subdirs if self._ignored(here / d, True) is None]
                    for name in names:
                        path = here / name
                        if (
                            name.endswith(".py")
                            and any(fnmatch_ex(p, path) for p in self.python_files)
                            and self._ignored(path, False) is None
                        ):
                            found.append(path)
            found.sort(key=lambda p: p.relative_to(self.root).parts)
            self._collected = found
        return self._collected

    def under_a_root(self, path: Path) -> bool:
        """Whether a bare run starts at `path` or above it."""
        return any(path == start or start in path.parents for start in self.roots())

    def explicit(self, path: Path) -> bool:
        """True when `path` is itself a testpath: an explicit argument, so `python_files` and
        the exclusions do not apply to it."""
        given = bool(self.positional or self.testpaths)
        return given and path in self.roots() and path != self.root

    def _ignored(self, entry: Path, is_dir: bool) -> str | None:
        rel = self._rel(entry)
        if entry.name == "__pycache__":
            return f"pytest never collects from {rel} (`__pycache__`)"

        listed = self._nearest(entry.parent, "collect_ignore")
        if listed is not None:
            conftest, value = listed
            where = self._rel(conftest.path)
            if isinstance(value, Unevaluable):
                return (
                    f"{where} sets `collect_ignore` in a form the gate cannot evaluate "
                    f"({value.why}), so it cannot say whether pytest collects {rel}"
                )
            for item in value:
                if _same_path(_absolute(conftest.path.parent, item), entry):
                    return f"`collect_ignore` in {where} names `{item}`, which excludes {rel}"
        for item in self.ignore:
            if _same_path(_absolute(self.root, item), entry):
                return f"`--ignore {item}` in addopts ({self.config_file}) excludes {rel}"

        globbed = self._nearest(entry.parent, "collect_ignore_glob")
        if globbed is not None:
            conftest, value = globbed
            where = self._rel(conftest.path)
            if isinstance(value, Unevaluable):
                return (
                    f"{where} sets `collect_ignore_glob` in a form the gate cannot evaluate "
                    f"({value.why}), so it cannot say whether pytest collects {rel}"
                )
            for item in value:
                if fnmatch.fnmatchcase(
                    entry.as_posix(), _absolute(conftest.path.parent, item).as_posix()
                ):
                    return f"`collect_ignore_glob` in {where} has `{item}`, which excludes {rel}"
        for item in self.ignore_glob:
            if fnmatch.fnmatchcase(entry.as_posix(), _absolute(self.root, item).as_posix()):
                return f"`--ignore-glob {item}` in addopts ({self.config_file}) excludes {rel}"

        if is_dir:
            if not self.collect_in_virtualenv and (
                (entry / "pyvenv.cfg").is_file() or (entry / "conda-meta" / "history").is_file()
            ):
                return (
                    f"{rel} is a virtualenv (it holds pyvenv.cfg or conda-meta/history), which "
                    "pytest skips unless --collect-in-virtualenv is given"
                )
            for pattern in self.norecursedirs:
                if fnmatch_ex(pattern, entry):
                    source = (
                        self.config_file
                        if self.norecursedirs != DEFAULT_NORECURSEDIRS
                        else ("pytest's defaults")
                    )
                    return (
                        f"the norecursedirs pattern `{pattern}` ({source}) excludes the "
                        f"directory {rel}"
                    )
        return None

    def _below(self, start: Path, path: Path) -> str | None:
        current = start
        parts = path.relative_to(start).parts
        for position, part in enumerate(parts):
            current = current / part
            why = self._ignored(current, is_dir=position < len(parts) - 1 or current.is_dir())
            if why:
                return why
        return None

    def excluded(self, path: Path) -> str | None:
        """Why a bare `pytest` run never collects the file `path`, or None when it does."""
        reasons: list[str] = []
        for start in self.roots():
            if path == start:
                return None
            if start in path.parents:
                why = self._below(start, path)
                if why is None:
                    return None
                reasons.append(why)
        if reasons:
            return reasons[0]
        if self.positional:
            return (
                f"{self._rel(path)} is outside the paths addopts gives pytest "
                f"({', '.join(self.positional)}), which is all a bare `pytest` run collects"
            )
        return (
            f"{self._rel(path)} is outside testpaths ({', '.join(self.testpaths)}), which is "
            "where a bare `pytest` run starts"
        )

    def deselected_by(self, nodeid: str) -> str | None:
        for prefix in self.deselect:
            if nodeid.startswith(prefix):
                return f"`--deselect {prefix}` in addopts ({self.config_file}) deselects {nodeid}"
        return None


def load_rules(root: Path) -> CollectionRules:
    return CollectionRules(Path(root))
