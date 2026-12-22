"""The pulse may not hold a prompt open, and a cut-short pulse must not run again on the next one.

THE DEFECT (measured 2026-12-21). The pulse runs in the UserPromptSubmit hook. Its full run
walks the whole Dream Studio home (`check_storage`): 733,281 files, 59.8 GB, 37.7 s. The hook
is killed at about 30 s, so the pulse never wrote its snapshot, the one-hour cooldown never
started, and every following prompt began the same walk and was killed the same way. Result:
every prompt waited about 30 s, and 1,064 killed runs left in-flight markers behind.

Three things hurt if wrong, one test each:
  1. the walk stays inside a budget, and says it stopped;
  2. stopping early does not turn a runtime that is already over its limit into a healthy one;
  3. a pulse that dies part-way still starts the cooldown.

THE REVIEW'S FINDING (round 3, five lanes, one defect). The first cut stamped the cooldown by
overwriting `timestamp`, so a killed run left OLD numbers under a NEW "Collected" time, the next
prompt said "Pulse check complete (cached) - HEALTHY" for an hour about a run that never
finished, and the `completed` flag written beside it had no reader. `timestamp` stays "when the
data was collected"; `attempted_at` is when a run last started; a run is unfinished when it is
newer. The tests after the first three pin that, and the stamp's position.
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
    # One file is already twice the limit, so the total is over it however few files a slow
    # machine reaches before the budget stops the walk (a tenth-of-the-limit file needed eleven,
    # and the macOS runner got four).
    slow_home(size=STORAGE_LIMITS["total_bytes"] * 2)
    issues = check_storage()
    assert any("on disk" in i for i in issues), issues


class _Killed(BaseException):
    """The hook's timeout: it is not an Exception, so `except Exception` does not stop it."""


class _Broke(Exception):
    """An ordinary failure inside the pulse (on-pulse.py swallows it)."""


OLD = "2026-01-01T00:00:00+00:00"


def _wire(monkeypatch, stored: dict, *, die=_Killed, buffer_dies: bool = False):
    """The pulse with its state in a dict, and one step of the run made to fail."""
    monkeypatch.setattr(pulse_collector.state, "read_pulse", lambda: dict(stored))
    monkeypatch.setattr(
        pulse_collector.state, "write_pulse", lambda data: (stored.clear(), stored.update(data))
    )
    monkeypatch.setattr(pulse_collector.state, "get_quiet_mode", lambda: 0)
    monkeypatch.setattr(pulse_collector.paths, "check_for_update", lambda: None)

    def fail():
        raise die

    monkeypatch.setattr(
        pulse_collector, "_import_and_rotate_buffer", fail if buffer_dies else (lambda: 0)
    )
    monkeypatch.setattr(pulse_collector, "generate_pulse", fail)


def _run_and_die(die=_Killed):
    with pytest.raises(die):
        pulse_collector.run_pulse_check()


def test_a_pulse_that_dies_part_way_still_starts_the_cooldown(monkeypatch):
    stored: dict = {}
    _wire(monkeypatch, stored)
    _run_and_die()
    assert (
        pulse_collector._cooldown_active()
    ), "the pulse died before it wrote anything, so the next prompt runs the whole pulse again"


def test_the_stamp_comes_before_every_slow_step_not_just_the_report(monkeypatch):
    # The slow work starts with the buffer import. A stamp placed after it leaves a kill there
    # with no cooldown, and the comment above the stamp says "before the work".
    stored: dict = {}
    _wire(monkeypatch, stored, buffer_dies=True)
    _run_and_die()
    assert pulse_collector._cooldown_active()


def test_a_killed_pulse_does_not_change_when_the_data_was_collected(monkeypatch):
    stored = {"timestamp": OLD, "health": "HEALTHY", "open_prs": 3}
    _wire(monkeypatch, stored)
    _run_and_die()
    assert stored["timestamp"] == OLD, "`ds pulse` prints this as 'Collected'; it must stay true"
    assert stored["attempted_at"] > OLD and stored["open_prs"] == 3


@pytest.mark.parametrize("die", [_Killed, _Broke], ids=["killed", "ordinary-exception"])
@pytest.mark.parametrize(
    "prior",
    [{}, {"timestamp": OLD, "health": "HEALTHY", "storage_issues": 0}],
    ids=["no-earlier-pulse", "earlier-healthy"],
)
def test_the_next_prompt_says_the_last_pulse_did_not_finish(monkeypatch, capsys, prior, die):
    stored = dict(prior)
    _wire(monkeypatch, stored, die=die)
    _run_and_die(die)
    capsys.readouterr()
    pulse_collector.run_pulse_check()  # the next prompt: inside the cooldown, the cached branch
    err = capsys.readouterr().err
    assert "did not finish" in err, err
    if not prior:
        # nothing was ever measured: no verdict and no zero counts that read as measurements
        assert "HEALTHY" not in err and "Storage warnings: 0" not in err, err
    else:
        assert OLD in err, "the figures shown must say when they were collected"


@pytest.mark.parametrize(
    "prior",
    [{}, {"timestamp": OLD, "health": "HEALTHY", "open_prs": 3}],
    ids=["no-earlier-pulse", "earlier-healthy"],
)
def test_ds_pulse_does_not_present_an_unfinished_run_as_collected(monkeypatch, capsys, prior):
    import argparse

    from interfaces.cli.commands import pulse as pulse_cmd

    stored = dict(prior)
    _wire(monkeypatch, stored)
    _run_and_die()
    capsys.readouterr()
    pulse_cmd.handle(argparse.Namespace(refresh=False))
    out = capsys.readouterr().out
    assert "did not finish" in out, out
    if prior:
        assert "Collected" in out and OLD in out, out
    else:
        assert "Collected" not in out and "Pulse - " not in out, out


def _finish_normally(monkeypatch, stored: dict):
    """The pulse with its state in a dict and every step succeeding."""
    import core.event_store.studio_db as studio_db

    _wire(monkeypatch, stored)
    stats = {
        "health": "HEALTHY",
        "stale_branches": 0,
        "overdue_milestones": 0,
        "open_prs": 0,
        "pending_drafts": 0,
        "stale_agents": 0,
        "storage_issues": 0,
        "degraded_skills": 0,
    }
    monkeypatch.setattr(pulse_collector, "generate_pulse", lambda: ("report", dict(stats)))
    # the snapshot insert goes to the authority; keep the test off the real machine
    monkeypatch.setattr(studio_db, "insert_operational_snapshot", lambda **_: None)


def test_a_pulse_that_finishes_leaves_nothing_unfinished(monkeypatch, capsys):
    # The finished-run write is what removes `attempted_at`. If it stops happening, the hook says
    # "the last run did not finish" every hour about runs that did (review round 4).
    stored: dict = {
        "timestamp": OLD,
        "attempted_at": "2026-01-02T00:00:00+00:00",
    }  # an earlier kill
    _finish_normally(monkeypatch, stored)
    pulse_collector.run_pulse_check()
    assert stored["timestamp"] > OLD and stored["health"] == "HEALTHY", stored
    assert "attempted_at" not in stored and not pulse_collector.pulse_unfinished(stored), stored
    capsys.readouterr()
    pulse_collector.run_pulse_check()  # the next prompt, inside the cooldown
    err = capsys.readouterr().err
    assert "did not finish" not in err and "Pulse check complete (cached)" in err, err


def test_ds_pulse_refresh_replaces_the_snapshot_and_clears_an_earlier_kill(monkeypatch, capsys):
    # `ds pulse --refresh` is the command the "did not finish" message tells the operator to run.
    # Its write must replace the snapshot like the hook's does: keeping the old timestamp or
    # `attempted_at` would leave the run looking unfinished and the figures looking old (round 5).
    import argparse

    from interfaces.cli.commands import pulse as pulse_cmd

    stored: dict = {"timestamp": OLD, "attempted_at": "2026-01-02T00:00:00+00:00"}
    _finish_normally(monkeypatch, stored)
    pulse_cmd.handle(argparse.Namespace(refresh=True))
    out = capsys.readouterr().out
    assert stored["timestamp"] > OLD and "attempted_at" not in stored, stored
    assert "did not finish" not in out and "Pulse - HEALTHY" in out, out


@pytest.mark.parametrize(
    "snapshot",
    [
        {"timestamp": "2026-01-01T00:00:00"},
        {"timestamp": OLD, "attempted_at": "2026-01-02T00:00:00"},
        {"timestamp": "2026-01-01T00:00:00", "attempted_at": "2026-01-02T00:00:00"},
        {"timestamp": "not a time", "attempted_at": "also not"},
        {"timestamp": 123, "attempted_at": ["2026-01-02T00:00:00+00:00"]},
    ],
    ids=[
        "naive-collected",
        "naive-attempt-aware-collected",
        "both-naive",
        "garbage",
        "not-strings",
    ],
)
def test_a_snapshot_with_a_naive_or_unreadable_time_does_not_raise(monkeypatch, snapshot):
    # The original `_cooldown_active` caught this and ran the pulse. The hook swallows an
    # exception, so one that escapes means the pulse silently never runs again.
    monkeypatch.setattr(pulse_collector.state, "read_pulse", lambda: dict(snapshot))
    assert isinstance(pulse_collector._cooldown_active(), bool)
    assert isinstance(pulse_collector.pulse_unfinished(snapshot), bool)


def test_a_recent_naive_time_still_holds_the_cooldown(monkeypatch):
    # Naive means UTC here, as everything else the pulse writes is UTC; "unreadable" would have
    # been the lazy fix, and would run the full pulse again on every prompt.
    from datetime import datetime, timezone

    recent = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()  # naive, UTC wall clock
    monkeypatch.setattr(pulse_collector.state, "read_pulse", lambda: {"timestamp": recent})
    assert pulse_collector._cooldown_active()
