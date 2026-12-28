"""``run_bounded`` contained by ``ds-rs contain``: the same ``BoundedRun`` as the Python path, case by case.

Machine-specific: it needs a ``ds-rs`` that has the ``contain`` command (``DS_RS_BIN``, or ``ds-rs`` on PATH). Marked
install_check, so it is never collected by default and FAILS (never skips) when the binary is absent. The Rust CI job
runs it against the release build.

    py -m pytest -m install_check tests/install_checks/test_native_contain.py

Every case runs twice, once with ``DS_NATIVE_CONTAIN=0`` (the Python path) and once with ``1``, and the two answers are
compared field by field. ``duration_s`` is a clock and is the one field not compared.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from core.verified_runs import native, proc
from core.verified_runs.proc import BoundedRun, keep_full_logs, run_bounded
from tests.unit.test_verified_run_proc import _BREAKAWAY, _CHECK, _wait_until_dead

pytestmark = pytest.mark.install_check

_FIELDS = ("exit_code", "timed_out", "output_tail", "output_chars")


def _both(
    monkeypatch, argv, cwd, env=None, timeout_s=30, max_output=4000
) -> tuple[BoundedRun, BoundedRun]:
    env = dict(os.environ) if env is None else env
    monkeypatch.setenv(proc.NATIVE_CONTAIN_ENV, "0")
    python = run_bounded(argv, cwd, env, timeout_s, max_output)
    monkeypatch.setenv(proc.NATIVE_CONTAIN_ENV, "1")
    contained = run_bounded(argv, cwd, env, timeout_s, max_output)
    return python, contained


def _same(python: BoundedRun, contained: BoundedRun) -> None:
    for name in _FIELDS:
        assert getattr(contained, name) == getattr(python, name), (name, python, contained)


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def test_the_binary_has_contain():
    exe = native.binary()
    assert exe is not None, "ds-rs is not built: set DS_RS_BIN or put it on PATH"
    assert proc._binary_knows_contain(
        exe, Path(exe).stat().st_mtime_ns
    ), "this ds-rs has no `contain` command"


def test_the_native_path_is_the_one_taken(monkeypatch, tmp_path: Path):
    """Without this, a silent fallback would make every comparison below Python against Python."""
    monkeypatch.setenv(proc.NATIVE_CONTAIN_ENV, "1")
    taken: list[str] = []
    real = proc._run_native

    def spy(*args, **kwargs):
        got = real(*args, **kwargs)
        taken.append("native" if got is not None else "declined")
        return got

    monkeypatch.setattr(proc, "_run_native", spy)
    ran = run_bounded(_py("print('x')"), tmp_path, dict(os.environ), 30)
    assert taken == ["native"] and ran.output_tail == "x\n"


@pytest.mark.parametrize(
    "code",
    [
        "print('hello')",
        "import sys; print('out'); sys.exit(7)",
        "import sys; sys.exit(255)",
        "import sys; sys.exit(-1)",
        "import os; os._exit(0)",
        "",
    ],
    ids=["ok", "seven", "255", "minus-one", "hard-exit", "nothing"],
)
def test_exit_codes_and_plain_output_are_the_same(monkeypatch, tmp_path, code):
    python, contained = _both(monkeypatch, _py(code), tmp_path)
    _same(python, contained)
    assert contained.timed_out is False


def test_standard_error_is_interleaved_with_standard_output_as_written(monkeypatch, tmp_path):
    code = (
        "import sys\n"
        "for i in range(40):\n"
        "    print('out', i, flush=True)\n"
        "    print('err', i, file=sys.stderr, flush=True)\n"
    )
    python, contained = _both(monkeypatch, _py(code), tmp_path, max_output=100_000)
    _same(python, contained)
    lines = contained.output_tail.splitlines()
    assert lines[:4] == ["out 0", "err 0", "out 1", "err 1"], lines[:4]


def test_newlines_encodings_and_invalid_bytes_decode_as_python_decodes_them(monkeypatch, tmp_path):
    code = (
        "import sys\n"
        "sys.stdout.buffer.write(b'crlf\\r\\nlone-cr\\rlf\\n')\n"
        "sys.stdout.buffer.write('h\\u00e9llo \\u2713 \\U0001F600\\n'.encode('utf-8'))\n"
        "sys.stdout.buffer.write(b'bad \\xff\\xfe \\xc3 tail\\n')\n"
        "sys.stdout.buffer.write(b'ends with cr\\r')\n"
    )
    python, contained = _both(monkeypatch, _py(code), tmp_path)
    _same(python, contained)
    assert "\r" not in contained.output_tail and "\ufffd" in contained.output_tail


def test_an_output_that_has_to_be_cut_is_cut_the_same_and_the_whole_log_goes_to_the_sink(
    monkeypatch, tmp_path
):
    code = "import sys\nfor i in range(3000):\n    print('line', i, 'x' * 40)\n"
    python, contained = _both(monkeypatch, _py(code), tmp_path, max_output=1000)
    # The marker names where the full log was kept; with no sink both say it was not.
    _same(python, contained)
    assert "characters omitted" in contained.output_tail and contained.output_chars > 1000

    kept: dict[str, str] = {}

    def sink(text: str, label: str) -> str:
        kept[os.environ[proc.NATIVE_CONTAIN_ENV]] = text
        return f"log-{os.environ[proc.NATIVE_CONTAIN_ENV]}.txt"

    for flag in ("0", "1"):
        monkeypatch.setenv(proc.NATIVE_CONTAIN_ENV, flag)
        with keep_full_logs(sink):
            run_bounded(_py(code), tmp_path, dict(os.environ), 30, 1000)
    assert kept["0"] == kept["1"] and kept["1"].count("\n") == 3000


def test_a_timeout_kills_the_command_and_reports_it_the_same(monkeypatch, tmp_path):
    code = "import time; print('started', flush=True); time.sleep(60)"
    started = time.monotonic()
    python, contained = _both(monkeypatch, _py(code), tmp_path, timeout_s=2)
    assert time.monotonic() - started < 40
    _same(python, contained)
    assert contained.timed_out is True and contained.exit_code is None
    assert contained.output_tail == "started\n"


def test_the_environment_is_replaced_not_extended_and_the_directory_is_honoured(
    monkeypatch, tmp_path
):
    work = tmp_path / "work"
    work.mkdir()
    code = (
        "import os\n"
        "print(os.getcwd())\n"
        "print(os.environ.get('ONLY_IN_THE_GIVEN_ENV'), os.environ.get('ONLY_IN_THIS_PROCESS'))\n"
    )
    given = {
        k: v for k, v in os.environ.items() if k.upper() in ("PATH", "SYSTEMROOT", "TEMP", "TMP")
    }
    given["ONLY_IN_THE_GIVEN_ENV"] = "yes"
    monkeypatch.setenv("ONLY_IN_THIS_PROCESS", "leaked")
    python, contained = _both(monkeypatch, _py(code), work, env=given)
    _same(python, contained)
    assert contained.output_tail.splitlines()[1] == "yes None"
    assert os.path.samefile(contained.output_tail.splitlines()[0], work)


def test_a_check_that_exits_does_not_leave_its_child_running(monkeypatch, tmp_path):
    script = tmp_path / "check.py"
    pid_file = tmp_path / "child.pid"
    script.write_text(_CHECK, encoding="utf-8")
    monkeypatch.setenv(proc.NATIVE_CONTAIN_ENV, "1")
    ran = run_bounded([sys.executable, str(script), str(pid_file)], tmp_path, os.environ.copy(), 20)
    assert ran.timed_out is False and ran.exit_code == 0, ran.output_tail
    assert _wait_until_dead(int(pid_file.read_text(encoding="utf-8")))


@pytest.mark.skipif(sys.platform != "win32", reason="the job object is Windows")
def test_a_windows_check_cannot_break_its_child_out_of_the_job(monkeypatch, tmp_path):
    script = tmp_path / "break.py"
    note = tmp_path / "note.txt"
    script.write_text(_BREAKAWAY, encoding="utf-8")
    monkeypatch.setenv(proc.NATIVE_CONTAIN_ENV, "1")
    ran = run_bounded([sys.executable, str(script), str(note)], tmp_path, os.environ.copy(), 20)
    assert ran.exit_code == 0, ran.output_tail
    assert note.read_text(encoding="utf-8") == "denied"


def test_a_command_that_cannot_start_raises_what_the_python_path_raises(monkeypatch, tmp_path):
    missing = [str(tmp_path / "no-such-program")]
    errors = []
    for flag in ("0", "1"):
        monkeypatch.setenv(proc.NATIVE_CONTAIN_ENV, flag)
        with pytest.raises(OSError) as raised:
            run_bounded(missing, tmp_path, dict(os.environ), 10)
        errors.append(type(raised.value))
    assert errors[0] is errors[1]
