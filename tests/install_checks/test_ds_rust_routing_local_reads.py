"""The flag-free local reads routed to Rust, each run through both implementations.

`ds pulse`, `ds grader profiles`, `ds eval baseline`, `ds mcp token`, `ds mcp client list` and
`ds verified-run capabilities`: commands that need neither a flag nor a positional, so the router
(which carries only `--home`) can hand them over. The spool command and the generic routing
checks live in `test_ds_rust_routing.py`; this file holds what is specific to these commands:
a table of home states and environments, and for each one either "Rust answers and prints what
Python prints" or "Rust declines (exit 78, no output, nothing written) and Python answers".

Machine-specific (needs `DS_RS_BIN`), marked install_check, fails rather than skips without the
binary. The Rust CI job runs it against the release build:

    DS_RS_BIN=rust/target/debug/ds-rs py -m pytest -m install_check tests/install_checks/test_ds_rust_routing_local_reads.py
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from interfaces.cli import ds_route
from tests.install_checks.test_ds_rust_routing import (
    _ds,
    _env,
    _real_binary,
    recording_wrapper,
)

pytestmark = pytest.mark.install_check

Setup = Callable[[Path], None]

DECLINED = ds_route.NOT_ROUTED


@pytest.fixture(scope="module")
def real_rs() -> Path:
    return _real_binary()


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Path:
    """A home with an authority Python migrated, copied for every scenario."""
    root = tmp_path_factory.mktemp("template")
    (root / "userprofile").mkdir()
    made = _ds(["--home", str(root / "h"), "migrate", "init"], root, DS_FORCE_PYTHON="1")
    assert made.returncode == 0, made.stderr.decode()
    return root


def snapshot(root: Path) -> dict[str, bytes | None]:
    """Every file under the home (the authority's -wal/-shm companions aside), and every
    directory: Python creates `meta/` just by looking for a pulse."""
    return {
        str(p.relative_to(root))
        + ("/" if p.is_dir() else ""): None if p.is_dir() else p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.suffix not in {".db-wal", ".db-shm"} and "userprofile" not in p.parts
    }


def write(home: Path, relative: str, content: str | bytes | dict) -> None:
    path = home / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, dict):
        content = json.dumps(content)
    if isinstance(content, str):
        content = content.encode("utf-8")
    path.write_bytes(content)


def pulse_file(content: str | bytes | dict) -> Setup:
    return lambda home: write(home, "h/meta/pulse-latest.json", content)


def token_file(content: str | bytes | dict) -> Setup:
    return lambda home: write(home, "h/state/mcp-token.json", content)


def baselines(rows: list[tuple]) -> Setup:
    def setup(home: Path) -> None:
        with sqlite3.connect(home / "h" / "state" / "studio.db") as conn:
            for row in rows:
                conn.execute(
                    "INSERT INTO ds_eval_baselines (eval_id, version, baseline_score, "
                    "last_run_score, last_run_at, regression_flag, regression_threshold, "
                    "run_count, last_updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    row,
                )
        conn.close()

    return setup


def nothing(_home: Path) -> None:
    return None


class Scenario:
    def __init__(
        self,
        words: str,
        setup: Setup = nothing,
        env: dict | None = None,
        *,
        mints_token: bool = False,
    ):
        self.words = tuple(words.split())
        self.mints_token = mints_token
        self.setup = setup
        self.env = env or {}

    def environment(self, home: Path) -> dict[str, str]:
        """The extra environment, `{HOME}` standing for this scenario's copy of the home."""
        return {k: v.replace("{HOME}", str(home)) for k, v in self.env.items()}


def _homes(tmp_path: Path, template: Path, scenario: Scenario) -> tuple[Path, Path]:
    homes = []
    for name in ("py", "rs"):
        home = tmp_path / name
        shutil.copytree(template, home)
        scenario.setup(home)
        homes.append(home)
    return homes[0], homes[1]


def _line(home: Path, words: tuple[str, ...]) -> list[str]:
    return ["--home", str(home / "h"), *words]


def _both(tmp_path, template, scenario, rs_bin):
    python_home, rust_home = _homes(tmp_path, template, scenario)
    before = snapshot(rust_home)
    expected = _ds(
        _line(python_home, scenario.words),
        python_home,
        DS_FORCE_PYTHON="1",
        **scenario.environment(python_home),
    )
    got = subprocess.run(
        [str(rs_bin), "ds", *_line(rust_home, scenario.words)],
        env=_env(rust_home, **scenario.environment(rust_home)),
        capture_output=True,
        timeout=300,
        check=False,
    )
    return python_home, rust_home, before, expected, got


def answered(tmp_path, template, scenario, rs_bin):
    """Rust answers: same stdout bytes, same exit code, same files left behind."""
    python_home, rust_home, _before, expected, got = _both(tmp_path, template, scenario, rs_bin)
    assert got.returncode != DECLINED, got.stderr.decode()
    assert got.stdout == expected.stdout, (got.stdout, expected.stdout)
    assert got.returncode == expected.returncode
    assert snapshot(rust_home) == snapshot(python_home)


def declined(tmp_path, template, scenario, rs_bin):
    """Rust declines before printing or writing; Python then answers through the router."""
    python_home, rust_home, before, expected, got = _both(tmp_path, template, scenario, rs_bin)
    assert got.returncode == DECLINED and got.stdout == b"", (got.returncode, got.stdout)
    assert snapshot(rust_home) == before, "a declined command wrote something"
    wrapper, log = recording_wrapper(tmp_path, rs_bin)
    routed = _ds(
        _line(rust_home, scenario.words),
        rust_home,
        DS_RS_BIN=str(wrapper),
        **scenario.environment(rust_home),
    )
    assert log.exists(), "the router asked Rust first"
    if scenario.mints_token:
        assert_same_but_the_minted_token(routed, expected, rust_home, python_home)
        return
    assert (routed.stdout, routed.returncode) == (expected.stdout, expected.returncode)
    assert snapshot(rust_home) == snapshot(python_home)


def assert_same_but_the_minted_token(routed, expected, rust_home: Path, python_home: Path) -> None:
    """`secrets.token_urlsafe(32)` differs per run: everything else must be equal, and the token
    printed must be the token stored."""
    answers = []
    for done, home in ((routed, rust_home), (expected, python_home)):
        assert done.returncode == 0
        shown = json.loads(done.stdout)
        stored = json.loads((home / "h" / "state" / "mcp-token.json").read_text(encoding="utf-8"))
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", shown["token"])
        assert stored["token"] == shown["token"]
        assert shown["created"] is True
        answers.append(({**shown, "token": ""}, {**stored, "token": ""}))
    assert answers[0] == answers[1]


# -- ds pulse --------------------------------------------------------------------------------

FULL = {
    "schema_version": 1,
    "health": "ATTENTION",
    "timestamp": "2026-03-01T10:00:00+00:00",
    "stale_branches": 3,
    "overdue_milestones": 0,
    "open_prs": 12,
    "pending_drafts": 1,
    "stale_agents": 2,
    "degraded_skills": 5,
    "escalations": 4,
    "ci_status": "success",
}

PULSE_ANSWERED = {
    "no pulse recorded": Scenario("pulse"),
    "an empty object": Scenario("pulse", pulse_file({})),
    "invalid JSON is an empty pulse": Scenario("pulse", pulse_file("{not json")),
    "an empty file": Scenario("pulse", pulse_file("")),
    "every counter": Scenario("pulse", pulse_file(FULL)),
    "zeros and nulls are not printed": Scenario(
        "pulse",
        pulse_file(
            {**FULL, "stale_branches": 0, "open_prs": None, "pending_drafts": "", "escalations": []}
        ),
    ),
    "no health": Scenario(
        "pulse", pulse_file({"timestamp": "2026-03-01T10:00:00Z", "open_prs": 1})
    ),
    "health that is not text": Scenario("pulse", pulse_file({**FULL, "health": None})),
    "health as a number": Scenario("pulse", pulse_file({**FULL, "health": 7})),
    "counters of other types": Scenario(
        "pulse",
        pulse_file(
            {
                **FULL,
                "stale_branches": 1.5,
                "open_prs": True,
                "pending_drafts": ["a", "b"],
                "stale_agents": {"x": 1, "y": [None, 2.0]},
                "escalations": 1e16,
                "degraded_skills": 1e-5,
            }
        ),
    ),
    "a long number": Scenario(
        "pulse", pulse_file('{"health": "X", "open_prs": 123456789012345678901234567890}')
    ),
    "an unfinished run": Scenario(
        "pulse", pulse_file({**FULL, "attempted_at": "2026-03-01T10:05:00+00:00"})
    ),
    "an older attempt is finished": Scenario(
        "pulse", pulse_file({**FULL, "attempted_at": "2026-03-01T09:00:00+00:00"})
    ),
    "an attempt and no collection": Scenario(
        "pulse", pulse_file({"health": "UNKNOWN", "attempted_at": "2026-03-01T10:05:00Z"})
    ),
    "an attempt and an empty collection": Scenario(
        "pulse",
        pulse_file({"health": "UNKNOWN", "attempted_at": "2026-03-01T10:05:00", "timestamp": ""}),
    ),
    "a naive attempt beside an aware collection": Scenario(
        "pulse",
        pulse_file(
            {
                **FULL,
                "attempted_at": "2026-03-01T10:00:01",
                "timestamp": "2026-03-01T10:00:00+00:00",
            }
        ),
    ),
    "offsets decide which is newer": Scenario(
        "pulse",
        pulse_file(
            {
                **FULL,
                "attempted_at": "2026-03-01T11:30:00+02:00",
                "timestamp": "2026-03-01T10:00:00+00:00",
            }
        ),
    ),
    "fractional seconds": Scenario(
        "pulse",
        pulse_file(
            {
                **FULL,
                "attempted_at": "2026-03-01T10:00:00.000001",
                "timestamp": "2026-03-01T10:00:00",
            }
        ),
    ),
    "equal times": Scenario(
        "pulse",
        pulse_file(
            {
                **FULL,
                "attempted_at": "2026-03-01T10:00:00Z",
                "timestamp": "2026-03-01T10:00:00+00:00",
            }
        ),
    ),
    "an attempt that is not text is no attempt": Scenario(
        "pulse", pulse_file({**FULL, "attempted_at": 5})
    ),
    "an empty attempt": Scenario("pulse", pulse_file({**FULL, "attempted_at": ""})),
    "schema version true": Scenario("pulse", pulse_file({**FULL, "schema_version": True})),
    "schema version zero": Scenario("pulse", pulse_file({**FULL, "schema_version": 0})),
    "a leap day": Scenario(
        "pulse",
        pulse_file(
            {
                **FULL,
                "attempted_at": "2024-02-29T23:59:59.5-12:00",
                "timestamp": "2024-03-01T11:59:59+00:00",
            }
        ),
    ),
    "NaN and infinity print as Python prints them": Scenario(
        "pulse", pulse_file('{"health": NaN, "open_prs": Infinity, "escalations": -Infinity}')
    ),
    "an attempt makes the rest unprinted": Scenario(
        "pulse", pulse_file('{"health": NaN, "attempted_at": "2026-03-01T10:05:00Z"}')
    ),
    "a duplicate key keeps the last value": Scenario(
        "pulse", pulse_file('{"health": "A", "open_prs": 1, "health": "B"}')
    ),
}

PULSE_DECLINED = {
    "a newer schema": Scenario("pulse", pulse_file({**FULL, "schema_version": 2})),
    "a schema version that is not an integer": Scenario(
        "pulse", pulse_file({**FULL, "schema_version": "1"})
    ),
    "a float schema version": Scenario("pulse", pulse_file({**FULL, "schema_version": 1.0})),
    "a pulse that is a list": Scenario("pulse", pulse_file("[1, 2]")),
    "a pulse that is a string": Scenario("pulse", pulse_file('"x"')),
    "a pulse that is not UTF-8": Scenario("pulse", pulse_file(b'{"health": "\xff"}')),
    "non-ASCII text": Scenario("pulse", pulse_file({**FULL, "health": "ÉTÉ"})),
    "a time spelled another way": Scenario(
        "pulse", pulse_file({**FULL, "attempted_at": "2026-03-01 10:05:00"})
    ),
    "a time that is not a time": Scenario("pulse", pulse_file({**FULL, "attempted_at": "soon"})),
    "an unreadable collection time beside an attempt": Scenario(
        "pulse", pulse_file({**FULL, "attempted_at": "2026-03-01T10:05:00Z", "timestamp": "later"})
    ),
}


@pytest.mark.parametrize("name", PULSE_ANSWERED)
def test_pulse_is_answered_as_python_answers(tmp_path, template, real_rs, name):
    answered(tmp_path, template, PULSE_ANSWERED[name], real_rs)


@pytest.mark.parametrize("name", PULSE_DECLINED)
def test_pulse_is_declined_where_only_python_answers(tmp_path, template, real_rs, name):
    declined(tmp_path, template, PULSE_DECLINED[name], real_rs)


def test_pulse_without_an_authority_is_left_to_python(tmp_path, template, real_rs):
    def drop(home: Path) -> None:
        (home / "h" / "state" / "studio.db").unlink()

    declined(tmp_path, template, Scenario("pulse", drop), real_rs)


# -- ds grader profiles ----------------------------------------------------------------------

CONFIG = {
    "default": {"provider_id": "cfg-default", "command": "cfgcmd", "model_id": "m-1"},
    "quality": {"provider_id": "q", "model_id": None},
    "migration": {"command": "only-command"},
    "completion": {},
}
CONFIG_ENV = {"DS_GRADER_PROFILE_CONFIG": "{HOME}/grader.json"}


def config_file(content: str | bytes | dict) -> Setup:
    return lambda home: write(home, "grader.json", content)


def with_config(content: str | bytes | dict, **extra: str) -> Scenario:
    return Scenario("grader profiles", config_file(content), {**CONFIG_ENV, **extra})


def role_env(**roles: str) -> dict[str, str]:
    return {f"DS_GRADER_PROFILE_{role.upper()}": argv for role, argv in roles.items()}


GRADER_ANSWERED = {
    "the built-in default": Scenario("grader profiles"),
    "an env override for one role": Scenario(
        "grader profiles", env=role_env(quality="codex exec --json")
    ),
    "an env override for every role": Scenario(
        "grader profiles",
        env=role_env(
            completion="a 1",
            correctness="b",
            quality="c --x",
            migration="d\te",
            falsification="f",
        ),
    ),
    "an env value of only blanks": Scenario("grader profiles", env=role_env(completion="   ")),
    "an empty env value is unset": Scenario("grader profiles", env=role_env(completion="")),
    "quoted words": Scenario("grader profiles", env=role_env(migration="'my tool' \"x y\" z\\ w")),
    "the config file": with_config(CONFIG),
    "a config with only a default": with_config({"default": {"provider_id": "d"}}),
    "a config entry with null and nested values": with_config(
        {"default": {"provider_id": ["a", {"b": 1.5}], "command": None, "model_id": "\u00e9"}}
    ),
    "env beats the config": with_config(CONFIG, **role_env(quality="winner")),
    "a config file that is not there": Scenario(
        "grader profiles", env={"DS_GRADER_PROFILE_CONFIG": "{HOME}/absent.json"}
    ),
    "a config file that is a directory": Scenario(
        "grader profiles", env={"DS_GRADER_PROFILE_CONFIG": "{HOME}/h"}
    ),
    "a config that is invalid JSON": with_config("{nope"),
    "a config that is a list": with_config("[1]"),
    "a config that is empty": with_config(""),
    "a config with a BOM": with_config(b"\xef\xbb\xbf{}"),
    "a repeated key": with_config('{"default": {"provider_id": "a", "provider_id": "b"}}'),
}

GRADER_DECLINED = {
    "the stub grader names Python's own path": Scenario(
        "grader profiles", env={"DS_GRADER_STUB": "{HOME}/stub.py"}
    ),
    "an env value shlex rejects": Scenario("grader profiles", env=role_env(quality="'open")),
    "a config entry that is not an object": with_config({"default": ["x"]}),
    "a role entry that is a string": with_config({"quality": "x", "default": {}}),
    "a config that is not UTF-8": with_config(b'{"default": {"command": "\xff"}}'),
}


@pytest.mark.parametrize("name", GRADER_ANSWERED)
def test_grader_profiles_is_answered_as_python_answers(tmp_path, template, real_rs, name):
    answered(tmp_path, template, GRADER_ANSWERED[name], real_rs)


@pytest.mark.parametrize("name", GRADER_DECLINED)
def test_grader_profiles_is_declined_where_only_python_answers(tmp_path, template, real_rs, name):
    declined(tmp_path, template, GRADER_DECLINED[name], real_rs)


# -- ds eval baseline ------------------------------------------------------------------------

ROWS = [
    ("b-eval", "1.0.0", 0.85, 0.9, "2026-03-01 10:00:00", 0, 0.1, 3, "2026-03-02 10:00:00"),
    ("a-eval", "2.0.0", 1.0, 1e-07, None, 1, 0.1, 1, "2026-03-02 10:00:00"),
    ("a-eval", "1.0.0", 0.1 + 0.2, 123456789.123456789, "t", 0, 1e22, 0, "\u00e9\u4e2d\U0001f600"),
    ("c-eval", "1.0.0", 0, 1, "x", 0, 0.1, 2**62, "y"),
]


def drop_table(home: Path) -> None:
    with sqlite3.connect(home / "h" / "state" / "studio.db") as conn:
        conn.execute("DROP TABLE ds_eval_baselines")
    conn.close()


def replace_authority(content: bytes) -> Setup:
    return lambda home: write(home, "h/state/studio.db", content)


def a_blob(home: Path) -> None:
    with sqlite3.connect(home / "h" / "state" / "studio.db") as conn:
        conn.execute(
            "INSERT INTO ds_eval_baselines (eval_id, version, baseline_score, last_run_score,"
            " last_run_at, regression_flag, regression_threshold, run_count, last_updated_at)"
            " VALUES ('blob', '1', 1, 1, x'00ff', 0, 0.1, 1, 'x')"
        )
    conn.close()


def bad_text(home: Path) -> None:
    with sqlite3.connect(home / "h" / "state" / "studio.db") as conn:
        conn.execute(
            "INSERT INTO ds_eval_baselines (eval_id, version, baseline_score, last_run_score,"
            " last_run_at, regression_flag, regression_threshold, run_count, last_updated_at)"
            " VALUES (CAST(x'ff' AS TEXT), '1', 1, 1, 'x', 0, 0.1, 1, 'x')"
        )
    conn.close()


EVAL_ANSWERED = {
    "no baselines": Scenario("eval baseline"),
    "several, in eval and version order": Scenario("eval baseline", baselines(ROWS)),
    "no table": Scenario("eval baseline", drop_table),
    "an empty file": Scenario("eval baseline", replace_authority(b"")),
    "a file that is not a database": Scenario(
        "eval baseline", replace_authority(b"not sqlite" * 50)
    ),
    "text that is not UTF-8": Scenario("eval baseline", bad_text),
}

EVAL_DECLINED = {
    "a value that is a blob": Scenario("eval baseline", a_blob),
    "no authority file (Python would create one)": Scenario(
        "eval baseline", lambda home: (home / "h" / "state" / "studio.db").unlink()
    ),
}


@pytest.mark.parametrize("name", EVAL_ANSWERED)
def test_eval_baseline_is_answered_as_python_answers(tmp_path, template, real_rs, name):
    answered(tmp_path, template, EVAL_ANSWERED[name], real_rs)


@pytest.mark.parametrize("name", EVAL_DECLINED)
def test_eval_baseline_is_declined_where_only_python_answers(tmp_path, template, real_rs, name):
    declined(tmp_path, template, EVAL_DECLINED[name], real_rs)


# -- ds mcp token / ds mcp client list -------------------------------------------------------

CLIENTS = {
    "schema_version": 2,
    "token": "root-token-value",
    "clients": {
        "zeta": {
            "token_hash": "deadbeef",
            "capabilities": ["work_order:close", "work_order:start"],
            "created_at": "2026-03-01T10:00:00+00:00",
        },
        "alpha": {
            "token_hash": "cafe",
            "capabilities": [],
            "created_at": "2026-03-01T10:00:00+00:00",
            "rotated_at": "2026-03-02T10:00:00+00:00",
        },
        "\u00e9t\u00e9": {"capabilities": ["x"], "n": 1.5, "nested": {"b": None, "a": [1, {}]}},
    },
}

MCP_ANSWERED = {
    "token: a stored token": Scenario("mcp token", token_file(CLIENTS)),
    "token: a stored token and no clients": Scenario(
        "mcp token", token_file({"token": "t0k-_-en"})
    ),
    "token: a token with non-ASCII text": Scenario(
        "mcp token", token_file({"token": "t\u00f6k\U0001f600"})
    ),
    "token: a stored token beside a repeated key": Scenario(
        "mcp token", token_file('{"token": "first", "token": "second"}')
    ),
    "list: no file": Scenario("mcp client list"),
    "list: invalid JSON": Scenario("mcp client list", token_file("{oops")),
    "list: a file that is a list": Scenario("mcp client list", token_file("[1]")),
    "list: no clients key": Scenario("mcp client list", token_file({"token": "t"})),
    "list: empty clients": Scenario("mcp client list", token_file({"clients": {}})),
    "list: clients": Scenario("mcp client list", token_file(CLIENTS)),
    "list: a v1 file": Scenario("mcp client list", token_file({"schema_version": 1, "token": "t"})),
}

MCP_DECLINED = {
    "token: no file (Python generates one)": Scenario("mcp token", mints_token=True),
    "token: an empty token": Scenario("mcp token", token_file({"token": ""}), mints_token=True),
    "token: a token that is not text": Scenario(
        "mcp token", token_file({"token": 5}), mints_token=True
    ),
    "token: invalid JSON (Python generates one)": Scenario(
        "mcp token", token_file("{x"), mints_token=True
    ),
    "token: not UTF-8": Scenario("mcp token", token_file(b'{"token": "\xff"}')),
    "list: not UTF-8": Scenario("mcp client list", token_file(b'{"clients": {"\xff": {}}}')),
    "list: clients that is not an object": Scenario(
        "mcp client list", token_file({"clients": ["a"]})
    ),
    "list: clients null": Scenario("mcp client list", token_file({"clients": None})),
    "list: a client record that is not an object": Scenario(
        "mcp client list", token_file({"clients": {"a": "x"}})
    ),
}


def scenario_id(table: dict[str, Scenario]) -> list[str]:
    return list(table)


@pytest.mark.parametrize("name", MCP_ANSWERED)
def test_mcp_reads_are_answered_as_python_answers(tmp_path, template, real_rs, name):
    answered(tmp_path, template, MCP_ANSWERED[name], real_rs)


@pytest.mark.parametrize("name", MCP_DECLINED)
def test_mcp_reads_are_declined_where_only_python_answers(tmp_path, template, real_rs, name):
    declined(tmp_path, template, MCP_DECLINED[name], real_rs)


# -- ds verified-run capabilities ------------------------------------------------------------


def test_verified_run_capabilities_is_answered_as_python_answers(tmp_path, template, real_rs):
    answered(tmp_path, template, Scenario("verified-run capabilities"), real_rs)


# -- the router ------------------------------------------------------------------------------

LOCAL_READS = [
    Scenario("pulse", pulse_file(FULL)),
    Scenario("grader profiles"),
    Scenario("eval baseline", baselines(ROWS)),
    Scenario("mcp token", token_file(CLIENTS)),
    Scenario("mcp client list", token_file(CLIENTS)),
    Scenario("verified-run capabilities"),
]


def test_every_command_of_this_file_is_on_the_routed_list():
    assert {s.words for s in LOCAL_READS} <= set(ds_route.ROUTED)
    assert {words for words in ds_route.ROUTED if words != ("spool", "ingest")} == {
        s.words for s in LOCAL_READS
    }


@pytest.mark.parametrize("scenario", LOCAL_READS, ids=lambda s: " ".join(s.words))
def test_the_launcher_runs_rust_and_prints_what_python_prints(
    tmp_path, template, real_rs, scenario
):
    python_home, rust_home = _homes(tmp_path, template, scenario)
    wrapper, log = recording_wrapper(tmp_path, real_rs)
    expected = _ds(
        _line(python_home, scenario.words),
        python_home,
        DS_FORCE_PYTHON="1",
        **scenario.environment(python_home),
    )
    routed = _ds(
        _line(rust_home, scenario.words),
        rust_home,
        DS_RS_BIN=str(wrapper),
        **scenario.environment(rust_home),
    )
    assert len(log.read_text().splitlines()) == 1, "the launcher did not call the Rust binary"
    assert (routed.stdout, routed.returncode) == (expected.stdout, expected.returncode)
    assert snapshot(rust_home) == snapshot(python_home)


@pytest.mark.parametrize("scenario", LOCAL_READS, ids=lambda s: " ".join(s.words))
def test_a_changed_rust_answer_is_caught(tmp_path, template, real_rs, scenario):
    """Mutation check: a binary that prints one extra line must fail the comparison."""
    mutant, _log = recording_wrapper(tmp_path, real_rs, mutate=True)
    with pytest.raises(AssertionError):
        answered(tmp_path, template, scenario, mutant)


@pytest.mark.parametrize(
    "line",
    [
        ["pulse", "--refresh"],
        ["grader", "profiles", "--grader-profile", "x"],
        ["grader", "probe"],
        ["eval", "baseline", "--live"],
        ["eval", "list"],
        ["eval", "run"],
        ["eval", "queue", "show"],
        ["eval", "registry", "list"],
        ["mcp", "token", "--rotate"],
        ["mcp", "client", "add", "x"],
        ["mcp", "serve"],
        ["verified-run", "marker", "p"],
        ["verified-run", "list"],
        ["prove"],
        ["ci", "watch"],
        ["analyze", "intake", "p"],
    ],
    ids=" ".join,
)
def test_a_command_that_is_not_a_flag_free_read_is_not_routed(line):
    """Flags and positionals are never forwarded, and the commands that need git, `gh`, a model,
    Docker or a server are not on the list: Python answers all of them."""
    report = ds_route.resolve(line)
    assert report["implementation"] == "python"


def test_the_binary_names_exactly_the_routed_list(real_rs):
    listed = json.loads(
        subprocess.run(
            [str(real_rs), "ds", "--routes"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        ).stdout
    )
    assert {tuple(r) for r in listed} == set(ds_route.ROUTED)
