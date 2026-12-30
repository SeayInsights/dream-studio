"""test_isolation (gate test-isolation): an inline fake over a stdlib method makes main() return 1.

Rule a-test-may-not-fake-a-stdlib-method-process-wide. The gate's own tests call ``run()``; the
push reads ``main()``. This plants the exact line that aborted the suite on 2026-09-06 -- an
inline lambda replacing ``stat`` on the type of a path -- in a temporary ``tests`` tree and
asserts the exit status of ``main(["--repo-root", ...])``.
"""

from __future__ import annotations

from pathlib import Path

from core.gates import test_isolation

_PLANTED = """
def test_skips_oversized_file(tmp_path, monkeypatch):
    f = tmp_path / "big.gd"
    monkeypatch.setattr(type(f), "stat", lambda self_, **_: object())
"""


def test_a_lambda_replacing_stat_on_every_path_makes_main_return_1(tmp_path: Path, capsys):
    planted = tmp_path / "tests" / "unit" / "test_planted_fake.py"
    planted.parent.mkdir(parents=True)
    planted.write_text(_PLANTED, encoding="utf-8")

    assert test_isolation.main(["--repo-root", str(tmp_path)]) == 1

    captured = capsys.readouterr()
    assert "process-wide-patch" in captured.out
    assert "test_planted_fake.py" in captured.out
    assert "FAILED" in captured.err
