"""The removal plan's generated tables and the check that the plan carries no figure typed by hand.

``docs/architecture/python-removal-plan.md`` quotes the inventory. Every table in it sits between
``<!-- pi:begin NAME -->`` and ``<!-- pi:end NAME -->`` and is written by
``py -m core.gates.python_inventory --write``. The check compares each block with what the code
renders **exactly**: there is no tolerance, so a figure in the plan is either generated or exact.

No figure that moves with an edit is in the plan. Git merges the plan by lines: two pull requests that
each add a shipped file to one surface would both rewrite a count on that surface's line (65 to 66),
merge without a conflict to the wrong total and leave the base stale until someone ran ``--write``. So
the committed tables list rows (surfaces, files, names), never totals; ``--report`` computes the
totals (files and lines per class, per surface, per step) from the shards and the checkout on demand.
Adjacent rows of one table, or two files whose names sort next to each other in one shard, can still
conflict when two pull requests add both; that is an ordinary textual conflict, never a silent one.

Prose carries no count. ``prose_figures`` finds a number written next to a noun the inventory
measures, in any phrasing, outside the generated blocks.
"""

from __future__ import annotations

import fnmatch
import re
import sys
import tomllib
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
from typing import Any

from core.gates import python_inventory as pi

REPO_ROOT = pi.REPO_ROOT
PLAN = pi.PLAN

_BLOCK = re.compile(
    r"(?P<head><!-- pi:begin (?P<name>[a-z0-9-]+)[^\n]*-->\n)(?P<body>.*?)(?P<tail><!-- pi:end (?P=name) -->)",
    re.DOTALL,
)

#: Import name of each declared dependency whose distribution name differs.
IMPORT_NAMES = {
    "pyyaml": "yaml",
    "scikit-learn": "sklearn",
    "python-multipart": "multipart",
    "jinja2": "jinja2",
}
#: The distribution a third-party import name is installed as, where the two differ.
DISTRIBUTION = {"elftools": "pyelftools", "yaml": "PyYAML", "sklearn": "scikit-learn"}


def _read(repo_root: Path, rel: str, texts: dict[str, str] | None = None) -> str:
    return pi._read(repo_root, rel, texts) or ""


def _owners(rows: list[dict[str, Any]]) -> str:
    return ", ".join(sorted({f"`{r['owner']}`" for r in rows})) or "nothing"


# ---------------------------------------------------------------------------------------------------
# Imports of third-party code
# ---------------------------------------------------------------------------------------------------


def _declared(repo_root: Path, texts: dict[str, str] | None = None) -> list[str]:
    data = tomllib.loads(_read(repo_root, "pyproject.toml", texts))
    project = data.get("project", {})
    deps = list(project.get("dependencies", []))
    for extra in project.get("optional-dependencies", {}).values():
        deps += extra
    return [re.split(r"[<>=!~ \[;]", d, maxsplit=1)[0].strip() for d in deps]


def _import_key(dist: str) -> str:
    return IMPORT_NAMES.get(dist.lower(), dist.lower().replace("-", "_"))


def _shipped_imports(
    inv: dict[str, Any], repo_root: Path, texts: dict[str, str] | None = None
) -> dict[str, list[dict[str, Any]]]:
    """``{top-level import name: shipped Python rows that import it}``."""
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in inv["rows"]:
        if r["kind"] == "python" and r["class"] == "shipped":
            src = _read(repo_root, r["path"], texts)
            facts = pi.file_facts(src, pi.module_name(r["path"]), r["path"].endswith("__init__.py"))
            for top in {n.split(".")[0].lower() for n in facts.imports if n}:
                out[top].append(r)
    return out


def third_party(
    inv: dict[str, Any], repo_root: Path
) -> tuple[list[tuple[str, list[dict[str, Any]]]], list[tuple[str, list[dict[str, Any]]]]]:
    """``(declared, undeclared)``: each declared dependency with the shipped rows that import it, and
    each imported name that is not the standard library, not code of this repository and not
    declared, with the rows that import it."""
    imports = _shipped_imports(inv, repo_root)
    declared = _declared(repo_root)
    declared_keys = {_import_key(d) for d in declared}
    # Code of this repository: a top-level package or module, or a sibling script that a script
    # imports by bare name (``import etl_home`` with its directory on ``sys.path``).
    first_party = {
        name.lower()
        for r in inv["rows"]
        if r["kind"] == "python"
        for name in (r["path"].split("/")[0].removesuffix(".py"), PurePosixPath(r["path"]).stem)
    }
    stdlib = {n.lower() for n in sys.stdlib_module_names}
    used = [(d, imports.get(_import_key(d), [])) for d in declared]
    missing = [
        (name, rows)
        for name, rows in sorted(imports.items())
        if name not in stdlib and name not in first_party and name not in declared_keys
    ]
    return used, missing


# ---------------------------------------------------------------------------------------------------
# Dependencies nothing imports, and files that name a Python file that is not there
# ---------------------------------------------------------------------------------------------------

#: The requirement files that declare what the SHIPPED application needs. ``requirements-dev.txt`` is
#: not one of them: it holds tools that are run by name (black, flake8, pytest) and the libraries the
#: tests import, so "nothing imports it" does not make a dev requirement dead.
_DEV_REQUIREMENTS = "requirements-dev.txt"
_REQUIREMENTS = re.compile(r"^requirements[\w.-]*\.txt$")
_REQUIREMENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _normal(dist: str) -> str:
    return dist.lower().replace("_", "-").replace(".", "-")


def _requirement_names(text: str) -> list[str]:
    """The distribution each requirement line of a ``requirements*.txt`` names (not options, not
    comments)."""
    names: list[str] = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        m = _REQUIREMENT_NAME.match(line) if line and not line.startswith("-") else None
        if m:
            names.append(m.group(0))
    return names


def declarations(
    inv: dict[str, Any], repo_root: Path, texts: dict[str, str] | None = None
) -> list[tuple[str, str]]:
    """``(file, distribution)`` for everything the shipped application declares: the dependencies and
    optional dependencies of ``pyproject.toml`` and every ``requirements*.txt`` but the dev one."""
    out = [("pyproject.toml", d) for d in _declared(repo_root, texts)]
    for r in inv["rows"]:
        path = r["path"]
        if "/" not in path and _REQUIREMENTS.match(path) and path != _DEV_REQUIREMENTS:
            out += [(path, d) for d in _requirement_names(_read(repo_root, path, texts))]
    return out


def _lock_roots(text: str) -> list[str]:
    """The distributions ``requirements.lock`` pins because ``requirements.txt`` asks for them (the
    entries annotated ``# via -r requirements.txt``)."""
    roots: list[str] = []
    name = None
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==", line)
        if m:
            name = m.group(1)
        elif name and re.search(r"#\s*(via\s+)?-r requirements\.txt\s*$", line):
            roots.append(name)
    return roots


def dependency_problems(
    inv: dict[str, Any], repo_root: Path, texts: dict[str, str] | None = None
) -> list[str]:
    """Problems the declared dependencies and the dangling references make.

    * A dependency the shipped application declares that no shipped Python file imports. It costs an
      install and a CVE surface for nothing; a library only the tests import belongs in
      ``requirements-dev.txt``.
    * ``requirements.lock`` out of step with ``requirements.txt``: a pinned root nobody asks for, or a
      requirement the lock does not pin.
    * A tracked file (a script, a workflow, a Dockerfile) that names a Python file that is not tracked.
    """
    out: list[str] = []
    imports = _shipped_imports(inv, repo_root, texts)
    for file, dist in declarations(inv, repo_root, texts):
        if not imports.get(_import_key(dist)):
            out.append(
                f"{file} declares {dist}, which no shipped Python file imports; remove it "
                f"(a library only the tests import belongs in {_DEV_REQUIREMENTS})"
            )
    wanted = {_normal(d) for d in _requirement_names(_read(repo_root, "requirements.txt", texts))}
    locked = {_normal(d) for d in _lock_roots(_read(repo_root, "requirements.lock", texts))}
    out += [
        f"requirements.lock pins {d} for requirements.txt, which does not ask for it"
        for d in sorted(locked - wanted)
    ]
    out += [
        f"requirements.txt asks for {d}, which requirements.lock does not pin"
        for d in sorted(wanted - locked)
    ]
    for r in inv["rows"]:
        out += [
            f"{r['path']} names the Python file {t}, which is not tracked"
            for t in r.get("unresolved_targets", [])
        ]
    return out


# ---------------------------------------------------------------------------------------------------
# Blocks
# ---------------------------------------------------------------------------------------------------


def _table(header: list[str], rows: list[list[str]]) -> str:
    out = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out) + "\n"


def _is_recorder(path: str) -> bool:
    return fnmatch.fnmatchcase(path, "rust/*/tools/*.py")


def effort(inv: dict[str, Any]) -> list[list[str]]:
    """Per step of the order of work, what it touches and how many files (``--report`` prints it; the
    committed plan lists the steps without the counts)."""
    rows = inv["rows"]
    rust_tests = [r for r in rows if r["kind"] == "rust-spawns-python" and r["class"] == "test"]
    recorders = [r for r in rows if r["kind"] == "python" and _is_recorder(r["path"])]
    unreached = [r for r in rows if r.get("reach") in ("none", "tests-only")]
    dangling = [r for r in rows if r.get("unresolved_targets")]
    surfaces = [s for s in pi.surface_table(inv) if s["named"] != "n/a"]
    launchers = [r for r in rows if r.get("rule", "").startswith(("S3", "S4"))]
    cut = inv.get("cutover") or {}
    return [
        ["0", "Rust test files that run live Python, to freeze as fixtures", str(len(rust_tests))],
        ["0", "golden recorders", str(len(recorders))],
        ["1", "shipped modules that nothing runs", str(len(unreached))],
        ["1", "files that name a Python file that does not exist", str(len(dangling))],
        ["2", "gates of the pre-push manifest", str(len(inv.get("gates", [])))],
        ["3", "`ds` leaf commands that run only in Python", str(cut.get("unrouted", 0))],
        ["4", "shipped surfaces that carry Python (each is a work order)", str(len(surfaces))],
        ["5", "launchers and dependency manifests", str(len(launchers))],
        ["7", "golden recorders", str(len(recorders))],
    ]


def render_blocks(inv: dict[str, Any], repo_root: Path = REPO_ROOT) -> dict[str, str]:
    """The text of every generated block of the plan, by name."""
    rows = inv["rows"]
    blocks: dict[str, str] = {}

    blocks["surfaces"] = _table(
        ["Surface", "Rust replacement", "Named by a crate", "Not covered"],
        [
            [
                f"`{s['surface']}`",
                s["replacement"],
                s["named"],
                "; ".join(s["partial"]) or "-",
            ]
            for s in pi.surface_table(inv)
        ],
    )

    blocks["unreached"] = _table(
        ["Packaged module", "Reached from"],
        [
            [f"`{r['path']}`", r["reach"]]
            for r in rows
            if r["kind"] == "python" and r.get("reach") in ("none", "tests-only")
        ],
    )
    blocks["launched"] = _table(
        ["Packaged module", "Started or loaded by"],
        [
            [f"`{r['path']}`", ", ".join(f"`{p}`" for p in r["launched_by"])]
            for r in rows
            if r.get("launched_by")
        ],
    )

    used, missing = third_party(inv, repo_root)
    blocks["third-party"] = _table(
        ["Declared dependency", "Imported by shipped code in"],
        [[d, _owners(rs)] for d, rs in used],
    )
    blocks["undeclared"] = _table(
        ["Imported name", "Imported by shipped code in"],
        [
            [f"`{n}`" + (f" ({DISTRIBUTION[n]})" if n in DISTRIBUTION else ""), _owners(rs)]
            for n, rs in missing
        ],
    )

    blocks["rust-python"] = _table(
        ["Rust file", "Class", "Runs Python through"],
        [
            [f"`{r['path']}`", r["class"], ", ".join(f"`{v}`" for v in r["via"])]
            for r in rows
            if r["kind"] == "rust-spawns-python"
        ],
    )
    blocks["dangling"] = _table(
        ["File that names a Python file that is not tracked"],
        [[f"`{r['path']}`"] for r in rows if r.get("unresolved_targets")],
    )

    other = [x["id"] for x in inv.get("gates", []) if x["runs"] != "python"]
    blocks["gates"] = (
        "Gates of `canonical/policies/pre-push.yaml` that are not started as a Python command: "
        + (", ".join(f"`{i}`" for i in other) or "none")
        + ".\n"
    )
    blocks["disposition-rules"] = _table(
        ["Rule", "Disposition", "Decided by"],
        [[f"`{k}`", d, text] for k, d, text in pi.DISPOSITION_RULES],
    )
    blocks["effort"] = _table(
        ["Step", "What it touches"], [[f"Step {row[0]}", row[1]] for row in effort(inv)]
    )
    return blocks


def headline(inv: dict[str, Any], repo_root: Path = REPO_ROOT) -> str:
    """The figures the plan does not carry, for ``--report``: classes, lines, tests, dispositions,
    the effort per step and the ``ds`` command counts."""
    rows = inv["rows"]
    out = ["[effort] step what files"]
    out += [f"  {step} {what} {n}" for step, what, n in effort(inv)]
    cut = inv.get("cutover") or {}
    if cut:
        out.append(
            f"[ds-commands] groups={cut['groups']} leaves={cut['leaves']} "
            f"routed={cut['routed']} unrouted={cut['unrouted']}"
        )
    g = inv.get("gates", [])
    out.append(f"[gates] total={len(g)} python={sum(1 for x in g if x['runs'] == 'python')}")
    out.append("[classes] class kind files lines")
    c: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    for r in rows:
        k = (r["class"], r["kind"])
        c[k][0] += 1
        c[k][1] += len(_read(repo_root, r["path"]).splitlines())
    out += [f"  {cls} {kind} {n} {ln}" for (cls, kind), (n, ln) in sorted(c.items())]
    out.append("[surfaces] surface shipped tooling lines test-files test-functions")
    sizes: dict[str, Counter[str]] = defaultdict(Counter)
    for r in rows:
        z = sizes[r["surface"]]
        src = _read(repo_root, r["path"])
        if r["class"] != "test":
            z["lines"] += len(src.splitlines())
        elif r["kind"] == "python":
            z["test_files"] += 1
            z["test_functions"] += pi.file_facts(src, "", False).test_functions
    for s in pi.surface_table(inv):
        z = sizes[s["surface"]]
        out.append(
            f"  {s['surface']} {s['shipped_files']} {s['tooling_files']} {z['lines']} "
            f"{z['test_files']} {z['test_functions']}"
        )
    d = Counter(r["disposition"] for r in rows if r["class"] == "test" and r["kind"] == "python")
    out.append(
        "[dispositions] " + " ".join(f"{k}={d.get(k, 0)}" for k in ("port", "freeze", "retire"))
    )
    rules = Counter(r["disposition_rule"][:2] for r in rows if r.get("disposition_rule"))
    out.append("[rules] " + " ".join(f"{k}={rules[k]}" for k in sorted(rules)))
    return "\n".join(out)


# ---------------------------------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------------------------------


def _first_difference(old: str, new: str) -> str:
    a, b = old.strip().splitlines(), new.strip().splitlines()
    for i in range(max(len(a), len(b))):
        x, y = (a[i] if i < len(a) else "<end>"), (b[i] if i < len(b) else "<end>")
        if x != y:
            return f"line {i + 1}: the plan has {x!r}, the code gives {y!r}"
    return "whitespace"


def plan_problems(repo_root: Path, inv: dict[str, Any], text: str | None = None) -> list[str]:
    """The plan must exist, carry every block exactly as the code renders it, and carry no typed
    figure. ``text`` stands for the document when a test checks a changed copy."""
    if text is None:
        text = pi._read(repo_root, PLAN, None)
    if text is None:
        return [f"{PLAN} is missing"]
    text = text.replace("\r\n", "\n")
    found = {m.group("name"): m.group("body") for m in _BLOCK.finditer(text)}
    out: list[str] = []
    live = render_blocks(inv, repo_root)
    for name, fresh in live.items():
        if name not in found:
            out.append(f"{PLAN}: generated block {name!r} is missing")
        elif found[name].strip() != fresh.strip():
            out.append(
                f"{PLAN}: block {name!r} differs from the code "
                f"({_first_difference(found[name], fresh)}); "
                "run `py -m core.gates.python_inventory --write`"
            )
    out.extend(f"{PLAN}: unknown generated block {n!r}" for n in found if n not in live)
    out.extend(prose_figures(text, live, inv))
    return out


def write_plan(repo_root: Path, inv: dict[str, Any]) -> bool:
    """Rewrite the blocks of the plan; whether the file changed."""
    plan = repo_root / PLAN
    if not plan.is_file():
        return False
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
    if new == text:
        return False
    plan.write_bytes(new.replace("\n", eol).encode("utf-8"))
    return True


# ---------------------------------------------------------------------------------------------------
# Figures typed by hand
# ---------------------------------------------------------------------------------------------------

#: The nouns the inventory measures. The vocabulary of ``prose_figures`` is these, the words of every
#: generated table's header, and the names of the classes, kinds and dispositions the rows carry.
UNIT_NOUNS = (
    "file",
    "line",
    "gate",
    "command",
    "surface",
    "crate",
    "test",
    "function",
    "module",
    "package",
    "script",
    "dependency",
    "launcher",
    "recorder",
    "workflow",
    "manifest",
    "route",
    "group",
    "fixture",
    "directory",
    "row",
    "import",
    "library",
    "class",
    "subcommand",
    "verb",
    "entry",
    "wheel",
    "suite",
    "case",
)

_NUMBER_WORDS = set(
    (
        "two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
        "sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety "
        "hundred thousand dozen"
    ).split()
)
_UNIT_WORDS = {"one", "two", "three", "four", "five", "six", "seven", "eight", "nine"}
#: A word before a number that says "the figure is" (``Files in the wheel: 446``, ``The number of test
#: files is 594``, ``Test files total 594``): the noun is then looked for behind the number.
_LINKS = {":", "is", "are", "was", "were", "total", "totals", "totalling", "totaling", "=", "count"}
_LOOK_BACK = 6
#: A number after one of these words is a label, not a count (``Step 1``, ``Python 3``).
_LABEL_BEFORE = {
    "step",
    "steps",
    "python",
    "py",
    "version",
    "v",
    "draft",
    "phase",
    "wo",
    "section",
    "rule",
    "rules",
    "no",
    "task",
}
_WINDOW = 4
_TOKEN = re.compile(
    r"(?<![\w.#/-])\d[\d,]*(?:\.\d+)?[kKmM]?(?![\w-])|[A-Za-z][A-Za-z_-]*|[.!?;:](?=\s|$)"
)
_NOT_NOUNS = {
    "the",
    "of",
    "a",
    "by",
    "from",
    "in",
    "step",
    "it",
    "and",
    "or",
    "that",
    "named",
    "reach",
}


def _stem(word: str) -> str:
    w = word.lower().strip("-_")
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith(("sses", "xes", "ches", "shes")):
        return w[:-2]
    if w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        return w[:-1]
    return w


def vocabulary(blocks: dict[str, str], inv: dict[str, Any] | None = None) -> set[str]:
    """The nouns a count of which is the inventory's business: ``UNIT_NOUNS``, every word in the
    header of a generated table, and the class and kind names of the rows."""
    words: set[str] = {_stem(n) for n in UNIT_NOUNS}
    for body in blocks.values():
        lines = body.splitlines()
        for i, ln in enumerate(lines[:-1]):
            if ln.startswith("|") and lines[i + 1].startswith("|---"):
                words.update(_stem(w) for w in re.findall(r"[A-Za-z][A-Za-z-]+", ln))
    for r in (inv or {}).get("rows", []):
        words.update(_stem(w) for w in re.split(r"[-_]", f"{r['class']}-{r['kind']}") if w)
    return words - {_stem(w) for w in _NOT_NOUNS}


def _is_number(tok: str) -> bool:
    """``594``, ``1,107``, ``160k``, ``two``, ``Twenty-two``, ``twenty-two`` (hyphenated number words)."""
    if tok[0].isdigit():
        return True
    low = tok.lower()
    if low in _NUMBER_WORDS:
        return True
    parts = low.split("-")
    return (
        len(parts) == 2
        and parts[0] in _NUMBER_WORDS
        and (parts[1] in _UNIT_WORDS or parts[1] in _NUMBER_WORDS)
    )


def _noun_in(tok: str, vocab: set[str]) -> bool:
    """Whether a word is, or ends in, a noun the inventory measures, whatever the hyphens and spaces:
    ``files``, ``test-modules``, ``testfiles``, ``subcommands``."""
    low = tok.lower().strip("-_")
    if _stem(low) in vocab:
        return True
    stemmed = _stem(low.replace("-", "").replace("_", ""))
    return any(len(w) >= 4 and stemmed.endswith(w) and stemmed != w for w in vocab)


def prose_figures(
    text: str, blocks: dict[str, str], inv: dict[str, Any] | None = None
) -> list[str]:
    """Numbers typed outside a generated block and outside fenced code that sit within a few words of a
    noun the inventory measures. The check is on position, not on a phrasing: ``594 test files``,
    ``594 test modules``, ``about 594 python test files``, ``77 of 155 ds commands``, ``160k lines``,
    ``18 pre-push gates``, ``gates: 18`` and ``two shipped surfaces`` are all found."""
    stripped = _BLOCK.sub("", text)
    stripped = re.sub(r"```.*?```", "", stripped, flags=re.DOTALL)
    stripped = stripped.replace("`", " ")
    vocab = vocabulary(blocks, inv)
    found: list[str] = []
    for para in re.split(r"\n\s*\n", stripped):
        tokens = [(m.group(0), m.start()) for m in _TOKEN.finditer(para)]
        for i, (tok, pos) in enumerate(tokens):
            if not _is_number(tok):
                continue
            if tok[0].isdigit() and i and tokens[i - 1][0].lower() in _LABEL_BEFORE:
                continue
            hit = None
            for nxt, _p in tokens[i + 1 : i + 1 + _WINDOW]:
                if nxt in (".", "!", "?", ";", ":"):
                    break
                if _noun_in(nxt, vocab):
                    hit = nxt
                    break
            if hit is None and i and tokens[i - 1][0].lower() in _LINKS:
                for prev, _p in reversed(tokens[max(0, i - _LOOK_BACK) : i - 1]):
                    if prev in (".", "!", "?", ";"):
                        break
                    if _noun_in(prev, vocab):
                        hit = prev
                        break
            if hit is not None:
                snippet = " ".join(para[max(0, pos - 20) : pos + 40].split())
                found.append(
                    f"{PLAN}: a figure typed by hand ({tok!r} before {hit!r}, near {snippet!r}); "
                    "state counts only inside generated blocks"
                )
    return found
