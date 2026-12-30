"""Every test file a gate manifest names must exist.

Three times in one day a manifest pointed at a file an earlier cull had deleted:

  canonical/workflows/pre-push.yaml  4 dead entries in `pin-tests`, so pytest
                                      errored on a missing path and the gate
                                      failed before running anything
  .github/workflows/ci.yml            test_gate_fixture_resurrection.py in the
                                      focused smoke list, deleted in 3b2dc373
  canonical/policies/review_checks.yaml  six checks naming evals that had been
                                      removed on purpose

The shape is always the same: a cull removes the thing and leaves the reference,
and nothing reads the reference until a push is already blocked by it. The cost
is not the broken gate -- it is that the gate fails for a reason unrelated to the
change being pushed, so whoever hits it learns nothing about their own work.

This is deliberately cheap and structural: it resolves paths, runs no tests, and
checks BOTH manifests, because fixing one at a time is what let this recur.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
PRE_PUSH = REPO_ROOT / "canonical" / "policies" / "pre-push.yaml"
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def test_harness_gate_manifest_is_under_policies(tmp_path):
    from core.gates.pre_push import DEFAULT_MANIFEST, load_manifest
    from core.projects.standards import GATE_MANIFEST_PATHS, gate_manifest_for

    assert DEFAULT_MANIFEST == PRE_PUSH
    assert PRE_PUSH.is_file()
    assert not (REPO_ROOT / "canonical" / "workflows" / "pre-push.yaml").exists()
    assert load_manifest() == yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))
    assert ("canonical", "policies", "pre-push.yaml") in GATE_MANIFEST_PATHS
    assert ("canonical", "workflows", "pre-push.yaml") not in GATE_MANIFEST_PATHS

    policy = tmp_path / "canonical" / "policies" / "pre-push.yaml"
    policy.parent.mkdir(parents=True)
    policy.write_text("gates: []\n", encoding="utf-8")
    legacy = tmp_path / "canonical" / "workflows" / "pre-push.yaml"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("gates: [legacy]\n", encoding="utf-8")
    resolved, error = gate_manifest_for(tmp_path)
    assert error is None
    assert resolved == policy


def _named_test_paths(text: str) -> list[str]:
    """Every tests/... path token in a blob of manifest text."""
    out = []
    for token in text.replace(",", " ").split():
        token = token.strip("\"'")
        if token.startswith("tests/") and token.endswith(".py"):
            out.append(token)
    return out


def test_pre_push_manifest_names_only_files_that_exist():
    gates = yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))["gates"]
    missing = []
    for gate in gates:
        for token in gate.get("command") or []:
            token = str(token)
            if token.startswith("tests/") and token.endswith(".py"):
                if not (REPO_ROOT / token).is_file():
                    missing.append(f"{gate['id']}: {token}")
    assert not missing, (
        "pre-push gates name test files that do not exist, so the gate fails before it"
        " runs anything:\n  " + "\n  ".join(missing)
    )


def test_ci_workflow_names_only_files_that_exist():
    missing = [
        token
        for token in _named_test_paths(CI.read_text(encoding="utf-8"))
        if not (REPO_ROOT / token).is_file()
    ]
    assert not missing, (
        "ci.yml names test files that do not exist, so the step fails on a missing path"
        " rather than on the change being tested:\n  " + "\n  ".join(sorted(set(missing)))
    )


def test_every_pre_push_gate_command_resolves():
    """A gate naming a module nobody wrote is the same defect one layer up, and it
    is how four review lanes shipped claiming detectors that did not exist."""
    import importlib

    gates = yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))["gates"]
    broken = []
    for gate in gates:
        command = [str(c) for c in (gate.get("command") or [])]
        if "-m" in command:
            module = command[command.index("-m") + 1]
            try:
                importlib.import_module(module)
            except Exception as exc:  # noqa: BLE001 - any import failure is the finding
                broken.append(f"{gate['id']}: {module} ({type(exc).__name__})")
        elif len(command) > 1 and command[1].endswith(".py"):
            if not (REPO_ROOT / command[1]).is_file():
                broken.append(f"{gate['id']}: {command[1]} (missing file)")
    assert not broken, "pre-push gates whose command does not resolve:\n  " + "\n  ".join(broken)


READINESS_TEST = "tests/unit/test_repo_publication_readiness.py"


def test_publication_readiness_is_in_a_gate_set():
    """The check that says whether the public repository is safe to publish ran in no gate
    set, and main runs no full suite, so it went red on placeholder paths and nobody knew
    (DEF-22). It must be named by a blocking pre-push gate AND by the pr-smoke job."""
    assert (REPO_ROOT / READINESS_TEST).is_file()

    gates = yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))["gates"]
    carriers = [
        gate["id"]
        for gate in gates
        if READINESS_TEST in [str(token) for token in gate.get("command") or []]
        and gate.get("tier", "blocking") == "blocking"
    ]
    assert carriers, f"no blocking pre-push gate runs {READINESS_TEST}"
    assert READINESS_TEST in _named_test_paths(
        CI.read_text(encoding="utf-8")
    ), f"ci.yml pr-smoke does not run {READINESS_TEST}"


def _gate_module_is_referenced(module: str, texts: dict[str, str]) -> bool:
    """True when anything outside the module itself and the tests names it: a manifest
    or workflow command, a `core.gates.<m>` import, a path, or a sibling import."""
    import re

    pattern = re.compile(
        rf"core[./]gates[./]{module}\b"
        rf"|from core\.gates import[^\n]*\b{module}\b"
        rf"|from \. import[^\n]*\b{module}\b"
        rf"|from \.{module} import"
    )
    own = f"core/gates/{module}.py"
    return any(pattern.search(text) for path, text in texts.items() if path != own)


def _non_test_sources() -> dict[str, str]:
    import subprocess

    tracked = subprocess.run(
        ["git", "ls-files"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=REPO_ROOT,
        timeout=60,
        check=True,
    ).stdout.splitlines()
    suffixes = (".py", ".yaml", ".yml", ".toml", ".json")
    return {
        path: (REPO_ROOT / path).read_text(encoding="utf-8", errors="replace")
        for path in tracked
        if path.endswith(suffixes)
        and not path.startswith("tests/")
        and (REPO_ROOT / path).is_file()
    }


def test_revert_commit_format_guard_is_wired_or_deleted():
    """core/gates/revert_commit_format.py was wired as the `revert-format` pre-push gate
    (R5, #575) and the gate was removed on purpose with twelve other bookkeeping gates
    (#752), leaving the module and a test that only called it: a check wired to nothing.
    The rule is not wanted, so the module is deleted. The general form is the guard: a
    module in core/gates that no manifest, workflow or importer names is a gate that
    runs nowhere, and it fails here rather than waiting to be found."""
    assert not (REPO_ROOT / "core" / "gates" / "revert_commit_format.py").exists()
    assert "revert_commit_format" not in PRE_PUSH.read_text(encoding="utf-8")

    texts = _non_test_sources()
    orphans = sorted(
        path.stem
        for path in (REPO_ROOT / "core" / "gates").glob("*.py")
        if path.stem != "__init__" and not _gate_module_is_referenced(path.stem, texts)
    )
    assert not orphans, (
        "core/gates modules that no manifest, workflow or importer names, so nothing"
        " runs them:\n  " + "\n  ".join(orphans) + "\nWire each into"
        " canonical/policies/pre-push.yaml or delete it with its test."
    )


# -- no module builds a sqlite file: URI by hand ----------------------------------------

_FILE_URI = None  # compiled lazily so the module imports nothing at collection time


def _uri_findings(source: str, path: str) -> list[str]:
    """Every place *source* hands SQLite a ``file:`` URI that was not made by ``as_uri()``.

    Chosen so the next spelling nobody has thought of is caught rather than listed.

    1. A string constant (outside a docstring) containing ``file:`` that is not prose (no space
       after the colon) is a hand-built URI, whatever it is then joined to -- including one
       inside SQL text, ``ATTACH 'file:{p}...'``. ``Path.as_uri()`` and ``connect_read_only``
       never leave one in source.
    2. A call that may turn URI handling on -- ``uri=`` anything but False, a ``**`` splat into
       ``connect``, or eight positional arguments to it -- must pass a first argument that is
       PROVABLY escaped: an ``.as_uri()`` call, a constant, an f-string / ``+`` / conditional
       whose every part is provably escaped, or a name assigned only from such expressions. A
       parameter, a subscript, an argument that merely sits beside an ``as_uri()`` that is
       discarded, or a branch that skips it, is unproven and fails.
    3. A string constant that parses as Python and calls ``connect`` (a script run by a
       subprocess) is scanned by the same rules.
    """
    import ast
    import re

    global _FILE_URI
    if _FILE_URI is None:
        _FILE_URI = re.compile(r"\bfile:(?!\s)")

    tree = ast.parse(source)
    found: list[str] = []
    docstrings = {
        id(body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and (body := node.body)
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    }

    def bindings(name: str, scope: ast.AST) -> list[ast.AST | None]:
        """Every value *name* is bound to in *scope*; None stands for an unprovable binding."""
        out: list[ast.AST | None] = []

        def target_has(node: ast.AST) -> bool:
            return any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(node))

        for n in ast.walk(scope):
            if isinstance(n, ast.Assign) and any(target_has(t) for t in n.targets):
                simple = any(isinstance(t, ast.Name) and t.id == name for t in n.targets)
                out.append(n.value if simple else None)
            elif isinstance(n, (ast.AnnAssign, ast.AugAssign)) and target_has(n.target):
                out.append(n.value)
            elif isinstance(n, ast.NamedExpr) and target_has(n.target):
                out.append(n.value)
            elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)) and target_has(n.target):
                out.append(None)
            elif isinstance(n, (ast.With, ast.AsyncWith)) and any(
                i.optional_vars is not None and target_has(i.optional_vars) for i in n.items
            ):
                out.append(None)
            elif isinstance(n, ast.ExceptHandler) and n.name == name:
                out.append(None)
            elif isinstance(n, (ast.Import, ast.ImportFrom)) and any(
                (a.asname or a.name.split(".")[0]) == name for a in n.names
            ):
                out.append(None)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                a = n.args
                every = [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]
                if any(x is not None and x.arg == name for x in every):
                    out.append(None)
        return out

    def escaped(node: ast.AST | None, scope: ast.AST, active: frozenset[str]) -> bool:
        if node is None:
            return False
        if isinstance(node, ast.Constant):
            return isinstance(node.value, str)
        if isinstance(node, ast.JoinedStr):
            return all(escaped(v, scope, active) for v in node.values)
        if isinstance(node, ast.FormattedValue):
            return escaped(node.value, scope, active)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return escaped(node.left, scope, active) and escaped(node.right, scope, active)
        if isinstance(node, ast.IfExp):
            return escaped(node.body, scope, active) and escaped(node.orelse, scope, active)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "as_uri" and not node.args and not node.keywords:
                return True
            if node.func.attr == "replace":
                return escaped(node.func.value, scope, active) and all(
                    isinstance(a, ast.Constant) for a in node.args
                )
            return False
        if isinstance(node, ast.Name):
            if node.id in active:
                return True  # a name defined in terms of itself adds nothing unescaped
            values = bindings(node.id, scope) or bindings(node.id, tree)
            return bool(values) and all(escaped(v, scope, active | {node.id}) for v in values)
        return False

    def may_enable_uri(call: ast.Call) -> bool:
        keyword = {k.arg: k.value for k in call.keywords}
        uri = keyword.get("uri")
        if uri is not None and not (isinstance(uri, ast.Constant) and uri.value is False):
            return True
        name = (
            call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
        )
        return name == "connect" and (None in keyword or len(call.args) >= 8)

    def visit(node: ast.AST, scope: ast.AST) -> None:
        where = getattr(scope, "name", "<module>")
        for child in ast.iter_child_nodes(node):
            inner = (
                child
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
                else scope
            )
            if (
                isinstance(child, ast.Constant)
                and isinstance(child.value, str)
                and id(child) not in docstrings
            ):
                if _FILE_URI.search(child.value):
                    found.append(
                        f"{path}:{child.lineno} in {where}() has a 'file:' URI in a string"
                    )
                if "connect" in child.value and "\n" in child.value:
                    try:
                        embedded = ast.parse(child.value)
                    except SyntaxError:
                        embedded = None
                    if embedded is not None:
                        found.extend(
                            f"{finding} [script in a string at line {child.lineno}]"
                            for finding in _uri_findings(child.value, path)
                        )
            if isinstance(child, ast.Call) and may_enable_uri(child):
                first = child.args[0] if child.args else None
                first = first or next(
                    (k.value for k in child.keywords if k.arg == "database"), None
                )
                if isinstance(first, ast.Starred) or not escaped(first, scope, frozenset()):
                    found.append(
                        f"{path}:{child.lineno} in {where}() opens a URI that is not provably"
                        " from as_uri()"
                    )
            visit(child, inner)

    visit(tree, tree)
    return found


#: Each source below is one way to get a path into a SQLite URI that survives no '#' or '%'.
_UNESCAPED_SPELLINGS = {
    "f-string": 'sqlite3.connect(f"file:{p}?mode=ro", uri=True)',
    "as_posix": 'sqlite3.connect(f"file:{Path(p).as_posix()}?mode=ro", uri=True)',
    "concatenation": 'sqlite3.connect("file:" + str(p) + "?mode=ro", uri=True)',
    "percent format": 'sqlite3.connect("file:%s?mode=ro" % p, uri=True)',
    "format": 'sqlite3.connect("file:{}?mode=ro".format(p), uri=True)',
    "named variable": 'uri = f"file:{p}?mode=ro"\nsqlite3.connect(uri, uri=True)',
    "split scheme": 'scheme = "file"\nsqlite3.connect(f"{scheme}:{p}", uri=True)',
    "parameter": "def f(uri):\n    return sqlite3.connect(uri, uri=True)",
    "keyword": 'sqlite3.connect(database=f"{p}?mode=ro", uri=True)',
    "no argument": "sqlite3.connect(uri=True)",
    "other alias": '_sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2.0)',
    "bare scheme string": 'URI = "file:" + p',
    # the survivors an independent review found
    "uri through a splat": 'kw = {"uri": True}\nsqlite3.connect(raw, **kw)',
    "uri passed positionally": "sqlite3.connect(raw, 5.0, 0, None, True, None, 128, True)",
    "as_uri discarded": "p.as_uri()\nsqlite3.connect(raw, uri=True)",
    "as_uri in one branch": "sqlite3.connect(p.as_uri() if c else raw, uri=True)",
    "as_uri then raw appended": "u = p.as_uri()\nu += raw\nsqlite3.connect(u, uri=True)",
    "as_uri then rebound": "u = p.as_uri()\nu = raw\nsqlite3.connect(u, uri=True)",
    "as_uri beside a raw part": 'sqlite3.connect(f"{p.as_uri()}{raw}", uri=True)',
    "uri in SQL text": "conn.execute(f\"ATTACH 'file:{p}?mode=ro' AS s\")",
    "script with a file: string": (
        "PROBE = \"import sqlite3, sys\\nc = sqlite3.connect('file:' + sys.argv[1], uri=True)\\n\""
    ),
    "script with an unproven argument": (
        'PROBE = "import sqlite3, sys\\nc = sqlite3.connect(sys.argv[1], uri=True)\\n"'
    ),
    "loop variable": "for u in uris:\n    sqlite3.connect(u, uri=True)",
}

_ESCAPED_SPELLINGS = {
    "as_uri inline": 'sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True)',
    "as_uri variable": (
        'def f(p):\n    uri = f"{p.as_uri()}?mode=ro"\n    return sqlite3.connect(uri, uri=True)'
    ),
    "as_uri then a constant": ("u = p.as_uri()\nu += '?mode=ro'\nsqlite3.connect(u, uri=True)"),
    "as_uri with a conditional flag": (
        "flags = 'mode=ro' if x else 'mode=ro&immutable=1'\n"
        "sqlite3.connect(p.as_uri() + '?' + flags, uri=True)"
    ),
    "as_uri edited by replace": "sqlite3.connect(p.as_uri().replace('//', '////', 1), uri=True)",
    "script that escapes": (
        'PROBE = "import sqlite3, sys\\nfrom pathlib import Path\\n'
        "db = Path(sys.argv[1])\\nc = sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)\\n\""
    ),
    "no uri": "sqlite3.connect(path)",
    "uri off": "sqlite3.connect(path, uri=False)",
    "a prose string": 'MSG = "the file: is missing"',
    "a prose f-string": 'MSG = f"{n}\\nFile: {p}"',
    "a leading prose word": 'MSG = "file: the path"',
    "a docstring": 'def f():\n    """Opens file:... URIs."""\n',
    "an unrelated connect": "sock.connect(addr)",
}


def test_the_scan_catches_every_spelling_of_a_hand_built_uri() -> None:
    """The scan itself: each way to assemble the URI is refused, each escaped way allowed."""
    for name, source in _UNESCAPED_SPELLINGS.items():
        assert _uri_findings(source, "x.py"), f"the scan let a {name} URI through"
    for name, source in _ESCAPED_SPELLINGS.items():
        assert not _uri_findings(source, "x.py"), f"the scan refused an escaped {name}"


def test_no_module_builds_a_sqlite_file_uri_by_hand() -> None:
    """Every production SQLite URI comes from ``Path.as_uri()`` -- the escaped spelling.

    23 readers built ``file:{path}?mode=ro`` from the path as written, and DEF-20 found it
    only because it fixed two of them. A ``#`` in the home directory ends the path there
    (the reader opens a different, empty database and judges "nothing recorded"), and a
    ``%41`` means ``A`` (the open fails). ``core.config.sqlite_readonly.connect_read_only``
    is the one function that opens the authority read-only; this refuses a hand-built URI
    anywhere in shipped source, whatever it is joined from.
    """
    findings: list[str] = []
    for path, text in _non_test_sources().items():
        if not path.endswith(".py"):
            continue
        findings.extend(_uri_findings(text, path))
    assert not findings, (
        "a SQLite file: URI built by hand (a '#' or '%' in the path breaks it); open the"
        " database with core.config.sqlite_readonly.connect_read_only, or build the URI"
        " from Path.as_uri():\n  " + "\n  ".join(sorted(findings))
    )
