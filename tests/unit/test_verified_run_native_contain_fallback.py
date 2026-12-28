"""The optional ``ds-rs contain`` path of ``run_bounded`` never changes what a run does when it is not taken.

No binary is needed here: the answer of ``ds-rs`` is faked where it matters, and "no binary" and "an older binary" are the
real thing. ``tests/install_checks/test_native_contain.py`` runs the same cases against a real ``ds-rs``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core.verified_runs import native, proc
from core.verified_runs.proc import run_bounded


def _count_runs_command(marker: Path) -> list[str]:
    """A command that appends a line to ``marker`` each time it runs."""
    code = f"open({str(marker)!r}, 'a').write('ran\\n'); print('done')"
    return [sys.executable, "-c", code]


def _runs(marker: Path) -> int:
    return len(marker.read_text(encoding="utf-8").splitlines()) if marker.exists() else 0


@pytest.fixture(autouse=True)
def _no_native_unless_asked(monkeypatch):
    monkeypatch.delenv(proc.NATIVE_CONTAIN_ENV, raising=False)


@pytest.fixture()
def never_native(monkeypatch):
    def refuse(*args, **kwargs):
        pytest.fail("ds-rs was asked to run a command it should not have been asked about")

    monkeypatch.setattr(proc, "_run_native", refuse)


@pytest.mark.parametrize(
    ("value", "wanted"),
    [
        ("1", True),
        ("true", True),
        (" Yes ", True),
        ("ON", True),
        ("0", False),
        ("false", False),
        ("no", False),
        ("off", False),
    ],
)
def test_the_switch_reads_the_usual_spellings(monkeypatch, value, wanted):
    monkeypatch.setenv(proc.NATIVE_CONTAIN_ENV, value)
    assert proc.native_contain_wanted() is wanted


@pytest.mark.parametrize("value", ["", "maybe"])
def test_a_value_that_is_neither_yes_nor_no_means_the_default(monkeypatch, value):
    monkeypatch.setenv(proc.NATIVE_CONTAIN_ENV, value)
    assert proc.native_contain_wanted() is proc._NATIVE_DEFAULT


def test_unset_means_the_documented_default(monkeypatch):
    assert proc.native_contain_wanted() is proc._NATIVE_DEFAULT


def test_switched_off_the_binary_is_not_even_looked_for(monkeypatch, tmp_path, never_native):
    monkeypatch.setenv(proc.NATIVE_CONTAIN_ENV, "0")
    monkeypatch.setattr(
        native, "binary", lambda: pytest.fail("looked for ds-rs while switched off")
    )
    ran = run_bounded(_count_runs_command(tmp_path / "m"), tmp_path, dict(os.environ), 30)
    assert ran.exit_code == 0 and ran.output_tail == "done\n"


def test_switched_on_with_no_binary_the_run_is_made_here_once(monkeypatch, tmp_path, never_native):
    monkeypatch.setenv(proc.NATIVE_CONTAIN_ENV, "1")
    monkeypatch.setattr(native, "binary", lambda: None)
    marker = tmp_path / "m"
    ran = run_bounded(_count_runs_command(marker), tmp_path, dict(os.environ), 30)
    assert (ran.exit_code, ran.output_tail, _runs(marker)) == (0, "done\n", 1)


def test_an_older_binary_without_contain_is_not_used(monkeypatch, tmp_path, never_native):
    """The interpreter stands in for a ``ds-rs`` that does not know ``contain``: it exits 2 on it."""
    monkeypatch.setenv(proc.NATIVE_CONTAIN_ENV, "1")
    monkeypatch.setattr(native, "binary", lambda: sys.executable)
    marker = tmp_path / "m"
    ran = run_bounded(_count_runs_command(marker), tmp_path, dict(os.environ), 30)
    assert (ran.exit_code, ran.output_tail, _runs(marker)) == (0, "done\n", 1)


def test_a_binary_that_declines_leaves_the_command_to_the_python_path_exactly_once(
    monkeypatch, tmp_path
):
    monkeypatch.setenv(proc.NATIVE_CONTAIN_ENV, "1")
    monkeypatch.setattr(native, "binary", lambda: sys.executable)
    monkeypatch.setattr(proc, "_binary_knows_contain", lambda exe, mtime: True)
    marker = tmp_path / "m"
    ran = run_bounded(_count_runs_command(marker), tmp_path, dict(os.environ), 30)
    assert (ran.exit_code, ran.output_tail, _runs(marker)) == (0, "done\n", 1)


def _fake_ds_rs(monkeypatch, answer: dict | str, output: bytes = b"", returncode: int = 0):
    """Make ``subprocess.run`` inside ``proc`` answer as ``ds-rs contain`` would, and write ``output`` where asked."""
    seen: dict = {}

    def run(cmd, **kwargs):
        seen["cmd"], seen["input"], seen["timeout"] = (
            cmd,
            kwargs.get("input"),
            kwargs.get("timeout"),
        )
        Path(cmd[cmd.index("--output") + 1]).write_bytes(output)
        text = answer if isinstance(answer, str) else json.dumps(answer)
        return subprocess.CompletedProcess(cmd, returncode, stdout=text, stderr="")

    monkeypatch.setattr(proc.subprocess, "run", run)
    return seen


def test_the_spec_handed_to_ds_rs_carries_the_command_the_directory_the_environment_and_the_limit(
    monkeypatch, tmp_path
):
    seen = _fake_ds_rs(monkeypatch, {"exit_code": 0, "signal": None, "timed_out": False})
    got = proc._run_native("ds-rs", ["prog", "a b", "c"], tmp_path, {"K": "V"}, 12.5)
    spec = json.loads(seen["input"])
    assert spec == {
        "argv": ["prog", "a b", "c"],
        "cwd": str(tmp_path),
        "env": {"K": "V"},
        "timeout_s": 12.5,
    }
    assert (
        seen["cmd"][:2] == ["ds-rs", "contain"] and seen["timeout"] == 12.5 + proc._NATIVE_GRACE_S
    )
    assert got == (0, False, "")


def test_a_timeout_has_no_exit_code_whatever_the_binary_reported(monkeypatch, tmp_path):
    _fake_ds_rs(monkeypatch, {"exit_code": 1, "signal": None, "timed_out": True}, b"partial\r\n")
    assert proc._run_native("ds-rs", ["p"], tmp_path, {}, 1) == (None, True, "partial\n")


@pytest.mark.skipif(os.name == "nt", reason="a signal is a POSIX thing")
def test_a_process_ended_by_a_signal_is_minus_the_signal_as_popen_reports_it(monkeypatch, tmp_path):
    _fake_ds_rs(monkeypatch, {"exit_code": None, "signal": 9, "timed_out": False})
    assert proc._run_native("ds-rs", ["p"], tmp_path, {}, 1)[0] == -9


@pytest.mark.skipif(os.name != "nt", reason="the unsigned exit code is Windows")
def test_a_windows_exit_code_is_the_unsigned_value_popen_reports(monkeypatch, tmp_path):
    _fake_ds_rs(monkeypatch, {"exit_code": -1073741819, "signal": None, "timed_out": False})
    assert proc._run_native("ds-rs", ["p"], tmp_path, {}, 1)[0] == 0xC0000005


@pytest.mark.parametrize(
    ("answer", "returncode"),
    [("not json", 0), ("[]", 0), ('{"unexpected": 1}', 0), ('{"timed_out": false}', 1), ("", 2)],
    ids=["garbage", "not-an-object", "no-verdict", "failed-before-running", "old-binary"],
)
def test_an_answer_that_is_not_a_verdict_means_nothing_ran(
    monkeypatch, tmp_path, answer, returncode
):
    _fake_ds_rs(monkeypatch, answer, returncode=returncode)
    assert proc._run_native("ds-rs", ["p"], tmp_path, {}, 1) is None


def test_an_output_that_could_not_be_handed_back_is_an_error_not_a_second_run(
    monkeypatch, tmp_path
):
    _fake_ds_rs(
        monkeypatch,
        {"exit_code": 0, "signal": None, "timed_out": False, "output_error": "disk full"},
    )
    with pytest.raises(OSError, match="disk full"):
        proc._run_native("ds-rs", ["p"], tmp_path, {}, 1)


def test_a_binary_that_cannot_be_started_declines(monkeypatch, tmp_path):
    def boom(*args, **kwargs):
        raise FileNotFoundError("gone")

    monkeypatch.setattr(proc.subprocess, "run", boom)
    assert proc._run_native("ds-rs", ["p"], tmp_path, {}, 1) is None


_SAMPLES = {
    "crlf": b"a\r\nb\r\n",
    "lone-cr": b"a\rb\rc",
    "ends-with-cr": b"text\r",
    "mixed": b"x\r\ny\rz\nw\r\r\n",
    "invalid": b"ok \xff\xfe \xc3 \xe2\x82 end",
    "truncated-multibyte": "ok \u2713".encode("utf-8")[:-1],
    "unicode": "h\u00e9llo \u2713 \U0001f600\r\n".encode("utf-8"),
    "empty": b"",
}


@pytest.mark.parametrize("name", sorted(_SAMPLES))
def test_decoding_matches_what_a_text_mode_pipe_makes_of_the_same_bytes(tmp_path, name):
    raw = _SAMPLES[name]
    source = tmp_path / "bytes.bin"
    source.write_bytes(raw)
    code = f"import sys; sys.stdout.buffer.write(open({str(source)!r}, 'rb').read())"
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc._decode(raw) == done.stdout


def test_decoding_matches_over_an_output_longer_than_a_pipe_chunk(tmp_path):
    raw = (b"line one\r\n" + b"\xff" + b"cr\r" + "\u2713\n".encode()) * 30_000
    source = tmp_path / "big.bin"
    source.write_bytes(raw)
    code = f"import sys; sys.stdout.buffer.write(open({str(source)!r}, 'rb').read())"
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    got = proc._decode(raw)
    # Not `assert got == done.stdout`: on a mismatch pytest would diff two 600 kB strings for minutes.
    assert len(got) == len(done.stdout) and got == done.stdout, (len(got), len(done.stdout))
