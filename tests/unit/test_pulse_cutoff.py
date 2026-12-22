"""The pulse may not hold a prompt open, and a cut-short pulse must not run again on the next one.

THE DEFECT (measured 2026-12-22). The pulse runs in the UserPromptSubmit hook. Its full run
walks the whole Dream Studio home (`check_storage`): 733,281 files, 59.8 GB, 37.7 s. The hook
is killed at about 30 s, so the pulse never wrote its snapshot, the one-hour cooldown never
started, and every following prompt began the same walk and was killed the same way. Result:
every prompt waited about 30 s, and 1,064 killed runs left in-flight markers behind.

Three things hurt if wrong, one test each:
  1. the walk stays inside a budget, and says it stopped;
  2. stopping early does not turn a runtime that is already over its limit into a healthy one;
  3. a pulse that dies part-way still starts the cooldown.
"""

from __future__ import annotations

import time

import pytest

from interfaces.cli import pulse_collector
from interfaces.cli.pulse_collector import STORAGE_LIMITS, check_storage


class _Entry:
    def __init__(self, size: int) -> None:
        self._size = size

    def is_file(self) -> bool:
        return True

    def stat(self):
        return type("S", (), {"st_size": self._size})()


class _SlowHome:
    """A home whose walk is slow: `count` files, `delay` seconds to reach each one."""

    def __init__(self, real, count: int, delay: float, size: int) -> None:
        self._real, self._count, self._delay, self._size = real, count, delay, size

    def rglob(self, _pattern):
        for _ in range(self._count):
            time.sleep(self._delay)
            yield _Entry(self._size)

    def __truediv__(self, other):
        return self._real / other


@pytest.fixture
def slow_home(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    (tmp_path / "events" / "spool").mkdir(parents=True)
    monkeypatch.setattr(pulse_collector, "STORAGE_WALK_BUDGET_SEC", 0.3, raising=False)

    def install(size: int):
        # 400 files x 10 ms is 4 s of walking; the budget is 0.3 s.
        monkeypatch.setattr(
            pulse_collector.paths, "user_data_dir", lambda: _SlowHome(tmp_path, 400, 0.01, size)
        )

    return install


def test_the_walk_stays_inside_its_budget_and_says_it_stopped(slow_home):
    slow_home(size=10)
    started = time.monotonic()
    issues = check_storage()
    elapsed = time.monotonic() - started
    assert elapsed < 2.0, f"the walk took {elapsed:.1f}s against a 0.3s budget"
    # Silence about what was not measured reads as healthy, which is how the original
    # storage blind spot lasted for months.
    assert any("measure" in i.lower() for i in issues), issues


def test_stopping_early_does_not_hide_a_runtime_already_over_its_limit(slow_home):
    # Each file is a tenth of the limit: the total is over it after eleven files.
    slow_home(size=STORAGE_LIMITS["total_bytes"] // 10)
    issues = check_storage()
    assert any("on disk" in i for i in issues), issues


def test_a_pulse_that_dies_part_way_still_starts_the_cooldown(monkeypatch):
    stored: dict = {}
    monkeypatch.setattr(pulse_collector.state, "read_pulse", lambda: dict(stored))
    monkeypatch.setattr(pulse_collector.state, "write_pulse", lambda data: stored.update(data))
    monkeypatch.setattr(pulse_collector.state, "get_quiet_mode", lambda: 0)
    monkeypatch.setattr(pulse_collector.paths, "warn_version_mismatch", lambda: None)
    monkeypatch.setattr(pulse_collector.paths, "check_for_update", lambda: None)
    monkeypatch.setattr(pulse_collector, "_import_and_rotate_buffer", lambda: 0)

    class _Killed(BaseException):
        """The hook's timeout: it is not an Exception, so `except Exception` does not stop it."""

    def die():
        raise _Killed

    monkeypatch.setattr(pulse_collector, "generate_pulse", die)

    with pytest.raises(_Killed):
        pulse_collector.run_pulse_check()

    assert pulse_collector._cooldown_active(), (
        "the pulse died before it wrote anything, so the next prompt runs the whole pulse again"
    )
