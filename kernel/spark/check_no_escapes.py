#!/usr/bin/env python3
"""Fail if the SPARK core contains a way to silence or bypass the prover.

Research on agent-written SPARK reports agents making failing proof obligations disappear with
`pragma Assume`, justification annotations, suppressed warnings, or by switching SPARK_Mode off.
The adoption gate for the SPARK slice therefore rejects them mechanically. Standard library only.

    check_no_escapes.py                scan src/ and driver/ and the project files
    check_no_escapes.py PATH ...       scan the given files or directories
    check_no_escapes.py --self-test    prove the checker itself works (see below)

Exit status: 0 clean, 1 an escape was found (or a self-test expectation failed), 2 usage.

Rules (each has a name; escape_fixtures/bad_<name>.* is a file that must trigger exactly it):
  assume              pragma Assume (also Assume_No_Proof-style spellings starting with Assume)
  annotate            pragma Annotate or an Annotate aspect (GNATprove justifications live there)
  warnings_off        pragma Warnings (Off, ...) in any form, which can hide a prover message
  spark_mode_off      SPARK_Mode => Off / pragma SPARK_Mode (Off) / (False)
  unchecked           Unchecked_Conversion, Unchecked_Deallocation, Unchecked_Access, Unchecked_Union
  suppress            pragma Suppress / Unsuppress / aspect Suppress (turns run-time checks off)
  import              pragma Import / Interface or an Import aspect (unproved body)
  export              pragma Export or an Export aspect, anywhere except capi/ (the C ABI layer,
                      whose bodies are SPARK_Mode and proved like the core; Export only names a
                      proved body for C)
  assertion_policy    pragma Assertion_Policy / Check_Policy / Overflow_Mode (changes what is proved)
  warnings_flag       -gnatws, -gnatwL-style blanket warning suppression, --warnings=off in a
                      project or script file
  checks_off          -gnatp, -gnato0 or -gnatVn in a project or script file: building the
                      proved code with its run-time checks removed (a proof of "no error" is
                      then not what runs). Keep the checks on.
  missing_spark_mode  an Ada unit outside driver/ that does not say SPARK_Mode (it would be skipped silently)

Comments (`--` to end of line) are ignored; string and character literals are scanned, so an
escape cannot be hidden in a string that a macro later expands.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

ADA_RULES: list[tuple[str, re.Pattern]] = [
    ("assume", re.compile(r"\bpragma\s+Assume\w*", re.I)),
    ("annotate", re.compile(r"\bpragma\s+Annotate\b|\bAnnotate\s*=>", re.I)),
    (
        "warnings_off",
        re.compile(
            r"\bpragma\s+Warnings\s*\(\s*(?:\w+\s*,\s*)?Off\b|\bpragma\s+Warnings\s*\(\s*Off\b|\bWarnings\s*=>\s*Off\b",
            re.I,
        ),
    ),
    ("spark_mode_off", re.compile(r"\bSPARK_Mode\s*(?:=>\s*|\(\s*)(?:Off|False)\b", re.I)),
    ("unchecked", re.compile(r"\bUnchecked_(?:Conversion|Deallocation|Access|Union)\b", re.I)),
    ("suppress", re.compile(r"\bpragma\s+(?:Unsuppress|Suppress\w*)\b|\bSuppress\s*=>", re.I)),
    ("import", re.compile(r"\bpragma\s+(?:Import|Interface)\b|\bImport\s*=>", re.I)),
    (
        "export",
        re.compile(
            r"\bpragma\s+Export\b|\bExport\s*=>|\bwith\s+Export\b|,\s*Export\s*(?:,|;|=>)", re.I
        ),
    ),
    (
        "assertion_policy",
        re.compile(r"\bpragma\s+(?:Assertion_Policy|Check_Policy|Overflow_Mode)\b", re.I),
    ),
]
FLAG_RULES: list[tuple[str, re.Pattern]] = [
    (
        "warnings_flag",
        re.compile(r"-gnatws\b|-gnatwL\b|--warnings\s*=\s*off\b|--no-warnings\b", re.I),
    ),
    ("checks_off", re.compile(r"-gnatp\b|-gnato0\b|-gnatVn\b", re.I)),
]
SPARK_MODE_ANY = re.compile(r"\bSPARK_Mode\b", re.I)

ADA_SUFFIXES = {".ads", ".adb", ".ada", ".adc"}
FLAG_SUFFIXES = {".gpr", ".sh", ".yml", ".yaml", ".ps1", ".adc"}


def strip_comments(text: str) -> str:
    """Remove Ada comments, leaving strings and character literals intact."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':  # string literal, "" is an escaped quote
            j = i + 1
            while j < n:
                if text[j] == '"':
                    if j + 1 < n and text[j + 1] == '"':
                        j += 2
                        continue
                    break
                if text[j] == "\n":
                    break
                j += 1
            out.append(text[i : j + 1])
            i = j + 1
        elif c == "'" and i + 2 < n and text[i + 2] == "'":  # character literal 'x'
            out.append(text[i : i + 3])
            i += 3
        elif c == "-" and text.startswith("--", i):
            j = text.find("\n", i)
            if j < 0:
                break
            i = j  # keep the newline
        else:
            out.append(c)
            i += 1
    return "".join(out)


def scan_text(text: str, suffix: str, in_core: bool, allow_export: bool = False) -> list[str]:
    """Rule names triggered by one file's text."""
    hits: list[str] = []
    if suffix in ADA_SUFFIXES:
        code = strip_comments(text)
        for name, pat in ADA_RULES:
            if name == "export" and allow_export:
                continue
            if pat.search(code):
                hits.append(name)
        if in_core and suffix in {".ads", ".adb"} and not SPARK_MODE_ANY.search(code):
            hits.append("missing_spark_mode")
    if suffix in FLAG_SUFFIXES:
        # project and script files: `--` starts a comment in .gpr only
        code = strip_comments(text) if suffix == ".gpr" else text
        for name, pat in FLAG_RULES:
            if pat.search(code):
                hits.append(name)
    return hits


def scan_file(path: Path, in_core: bool, allow_export: bool = False) -> list[str]:
    return scan_text(
        path.read_text(encoding="utf-8", errors="replace"),
        path.suffix.lower(),
        in_core,
        allow_export,
    )


def iter_files(paths: list[Path]):
    for p in paths:
        if p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and f.suffix.lower() in ADA_SUFFIXES | FLAG_SUFFIXES:
                    yield f
        elif p.is_file():
            yield p


def default_targets() -> list[tuple[Path, bool]]:
    targets: list[tuple[Path, bool]] = [
        (HERE / "src", True),
        (HERE / "capi", True),
        (HERE / "driver", False),
    ]
    targets += [(f, False) for f in sorted(HERE.glob("*.gpr"))]
    targets += [(f, False) for f in sorted(HERE.glob("*.sh"))]
    return [(p, c) for p, c in targets if p.exists()]


def may_export(f: Path) -> bool:
    """Export is allowed only for files under kernel/spark/capi."""
    return (HERE / "capi") in f.resolve().parents


def run(targets: list[tuple[Path, bool]]) -> int:
    bad = 0
    for root, core in targets:
        for f in iter_files([root]):
            hits = scan_file(f, core, may_export(f))
            if hits:
                bad += 1
                print(f"ESCAPE {f}: {', '.join(hits)}")
    if bad:
        print(f"{bad} file(s) contain a way around the prover", file=sys.stderr)
        return 1
    print("no escapes found")
    return 0


def self_test() -> int:
    """The checker must fail on every bad_<rule> fixture, naming that rule, and pass clean ones."""
    fixtures = HERE / "escape_fixtures"
    failures: list[str] = []
    seen_rules: set[str] = set()
    for f in sorted(fixtures.iterdir()):
        if not f.is_file():
            continue
        hits = scan_file(f, in_core=True)
        stem = f.stem
        if stem.startswith("bad_"):
            rule = stem[len("bad_") :].split("__")[0]
            seen_rules.add(rule)
            if rule not in hits:
                failures.append(f"{f.name}: expected rule {rule!r}, got {hits}")
        elif stem.startswith("good_"):
            if hits:
                failures.append(f"{f.name}: expected clean, got {hits}")
        else:
            failures.append(f"{f.name}: fixture name must start with bad_ or good_")
    # capi/ may export, but never import: the allowance must not widen to anything else.
    if "export" in scan_file(fixtures / "bad_export.ads", True, allow_export=True):
        failures.append("bad_export.ads still flagged where Export is allowed (capi/)")
    if "import" not in scan_file(fixtures / "bad_import.ads", True, allow_export=True):
        failures.append("bad_import.ads not flagged where Export is allowed (capi/)")
    every = {name for name, _ in ADA_RULES + FLAG_RULES} | {"missing_spark_mode"}
    for rule in sorted(every - seen_rules):
        failures.append(f"no fixture for rule {rule!r}")
    # The shipped core must itself be clean (the real gate).
    if run(default_targets()) != 0:
        failures.append("the shipped sources contain an escape")
    if failures:
        for m in failures:
            print("SELF-TEST FAIL:", m, file=sys.stderr)
        return 1
    print(f"self-test ok: {len(seen_rules)} rules each triggered by their own fixture")
    return 0


def main(argv: list[str]) -> int:
    if argv == ["--self-test"]:
        return self_test()
    if argv and argv[0].startswith("-"):
        print(__doc__, file=sys.stderr)
        return 2
    if argv:
        return run([(Path(a), "driver" not in Path(a).parts) for a in argv])
    return run(default_targets())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
