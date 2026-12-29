"""The SPARK core may not contain a way around the prover, and the checker that says so is itself checked.

``kernel/spark/check_no_escapes.py`` rejects ``pragma Assume``, ``Annotate``, warnings switched off,
``SPARK_Mode => Off``, unchecked conversions, ``Suppress``, ``Import``, ``Export`` outside the C ABI
layer, assertion-policy changes, blanket warning flags, run-time checks switched off in a project
file, and an Ada unit with no ``SPARK_Mode``. Each of those twelve rules has a fixture in
``kernel/spark/escape_fixtures`` that must trigger exactly it. These tests run the checker the way CI
does and then plant an escape in a copy of the real sources, so a checker that stopped looking
fails here and not after a proof was quietly weakened.

Nothing here needs the Ada toolchain: the checker is standard-library Python.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SPARK = REPO / "kernel" / "spark"


def _checker(directory: Path) -> Path:
    return directory / "check_no_escapes.py"


def _run(directory: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", str(_checker(directory)), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _load_checker():
    spec = importlib.util.spec_from_file_location("check_no_escapes", _checker(SPARK))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def spark_copy(tmp_path: Path) -> Path:
    """The checker, the sources, the project files and the fixtures, with no build output."""
    dest = tmp_path / "spark"
    shutil.copytree(
        SPARK, dest, ignore=shutil.ignore_patterns("obj", "lib", "bin", "gnatprove", "__pycache__")
    )
    return dest


def test_selftest_passes_and_each_rule_has_a_fixture():
    result = _run(SPARK, "--self-test")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "self-test ok: 12 rules each triggered by their own fixture" in result.stdout

    checker = _load_checker()
    rules = {name for name, _ in checker.ADA_RULES + checker.FLAG_RULES} | {"missing_spark_mode"}
    assert len(rules) == 12
    fixtures = {
        f.stem[len("bad_") :].split("__")[0]
        for f in (SPARK / "escape_fixtures").iterdir()
        if f.stem.startswith("bad_")
    }
    assert rules <= fixtures, f"rules without a fixture: {sorted(rules - fixtures)}"


def test_the_shipped_core_is_clean():
    result = _run(SPARK)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no escapes found" in result.stdout


@pytest.mark.parametrize(
    "relative, planted, rule",
    [
        ("src/event_gate.adb", "\npragma Assume (True);\n", "assume"),
        (
            "src/event_text.adb",
            '\npragma Annotate (GNATprove, False_Positive, "x", "y");\n',
            "annotate",
        ),
        ("src/event_routes.ads", "\npragma Suppress (All_Checks);\n", "suppress"),
        ("src/event_gate.ads", '\npragma Import (C, Foo, "foo");\n', "import"),
        # Export is allowed only in capi/: the same line in the core is an escape.
        ("src/event_gate.ads", '\npragma Export (C, Foo, "foo");\n', "export"),
        ("capi/dsk_abi.adb", '\npragma Import (C, Foo, "foo");\n', "import"),
        # An escape named only in a comment is not an escape: the checker is not a blunt text search.
        ("src/event_gate.adb", "\n--  pragma Assume (True);\n", None),
    ],
)
def test_an_escape_planted_in_a_copy_of_the_real_sources_is_caught(
    spark_copy: Path, relative: str, planted: str, rule: str | None
):
    target = spark_copy / relative
    target.write_text(target.read_text(encoding="utf-8") + planted, encoding="utf-8", newline="\n")
    result = _run(spark_copy)
    if rule is None:
        assert result.returncode == 0, result.stdout + result.stderr
        return
    assert result.returncode == 1, result.stdout + result.stderr
    named = [
        line
        for line in result.stdout.splitlines()
        if line.startswith("ESCAPE") and relative.split("/")[-1] in line
    ]
    assert named and rule in named[0], result.stdout


def test_run_time_checks_switched_off_in_a_project_file_are_caught(spark_copy: Path):
    gpr = spark_copy / "spark_core_lib.gpr"
    text = gpr.read_text(encoding="utf-8")
    assert '"-gnatwa"' in text, "the project file changed shape; update this test"
    gpr.write_text(text.replace('"-gnatwa"', '"-gnatwa", "-gnatp"'), encoding="utf-8", newline="\n")
    result = _run(spark_copy)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "checks_off" in result.stdout


def test_a_unit_without_spark_mode_is_caught(spark_copy: Path):
    unit = spark_copy / "src" / "event_routes.adb"
    text = unit.read_text(encoding="utf-8")
    assert "with SPARK_Mode is" in text
    unit.write_text(text.replace(" with SPARK_Mode is", " is"), encoding="utf-8", newline="\n")
    result = _run(spark_copy)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "missing_spark_mode" in result.stdout
