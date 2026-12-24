"""`--home` means home for everything a command writes; telemetry needs a real install.

Measured 2026-09-23 with Dream Studio uninstalled: `ds --home <scratch> work-order create`
reported ok:true, wrote its event into the DEFAULT spool, created a default studio.db, and
left the --home authority with zero rows. The pre-push telemetry guard -- "emit if
~/.dream-studio exists" -- then saw that resurrected directory and wrote 514 gate events
into a home the operator had removed.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from core.config.sqlite_bootstrap import bootstrap_database

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = "2026-09-23T00:00:00+00:00"


def _authority(home: Path) -> Path:
    db = home / "state" / "studio.db"
    db.parent.mkdir(parents=True)
    bootstrap_database(db)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects (project_id, name, description, status, created_at,"
        " updated_at) VALUES ('p', 'P', '', 'active', ?, ?)",
        (NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_milestones (milestone_id, project_id, title, status,"
        " created_at, updated_at) VALUES ('m', 'p', 'M', 'active', ?, ?)",
        (NOW, NOW),
    )
    conn.commit()
    conn.close()
    return db


def test_a_mutation_under_home_writes_nothing_to_the_default_home(tmp_path):
    """The measured defect, end to end through the real CLI in a subprocess: the default
    home is pointed at a scratch directory, so a leak is visible without touching the
    operator's."""
    fake_user = tmp_path / "user"
    fake_user.mkdir()
    home = tmp_path / "home"
    db = _authority(home)

    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("DREAM_STUDIO_HOME", "DS_SPOOL_ROOT", "DREAM_STUDIO_DB_PATH")
    }
    env["USERPROFILE"] = str(fake_user)
    env["HOME"] = str(fake_user)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "interfaces.cli.ds",
            "--home",
            str(home),
            "work-order",
            "create",
            "p",
            "--milestone",
            "m",
            "--title",
            "probe",
            "--description",
            "A probe work order proving where the writes land when only --home is given.",
            "--type",
            "infrastructure",
            "--module-boundary",
            "core/x",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    assert result.returncode == 0, result.stdout[-600:] + result.stderr[-600:]

    leaked = [p for p in fake_user.rglob("*") if p.is_file()]
    assert leaked == [], f"--home leaked into the default home: {leaked[:5]}"

    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(
            "SELECT count(*) FROM business_work_orders WHERE title = 'probe'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert rows == 1, "the work order did not land in the --home authority"


def test_pre_push_telemetry_needs_an_install_not_a_directory(tmp_path, monkeypatch):
    """A directory any stray write can create is not an install: the guard let 514 gate
    events into one. Only the installer writes config/runtime.json."""
    from core.gates import pre_push

    monkeypatch.delenv("DS_SPOOL_ROOT", raising=False)
    home = tmp_path / ".dream-studio"
    (home / "events").mkdir(parents=True)  # what a stray write leaves behind
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(home))
    assert pre_push._telemetry_home_exists() is False

    (home / "config").mkdir()
    (home / "config" / "runtime.json").write_text("{}", encoding="utf-8")
    assert pre_push._telemetry_home_exists() is True


def test_the_home_export_ends_with_the_command(tmp_path, monkeypatch):
    """An in-process caller must not inherit it: the test suite calls `ds main` in-process,
    and a permanent export would steer every later test's events into a deleted tmp dir."""
    from interfaces.cli import ds

    for key in ("DREAM_STUDIO_HOME", "DS_SPOOL_ROOT", "DREAM_STUDIO_DB_PATH"):
        monkeypatch.delenv(key, raising=False)
    seen = {}

    def spy(parser, args, source_root, home):
        seen.update({k: os.environ.get(k) for k in ("DREAM_STUDIO_HOME", "DS_SPOOL_ROOT")})
        return 0

    monkeypatch.setattr(ds, "_run", spy)
    home = tmp_path / "home"
    assert ds.main(["--home", str(home), "version"]) == 0
    assert seen["DS_SPOOL_ROOT"] == str(home.resolve() / "events"), "not set during the command"
    assert "DS_SPOOL_ROOT" not in os.environ, "the export outlived the command"


def test_the_flag_wins_over_an_inherited_home_and_gives_it_back(tmp_path, monkeypatch):
    """The runtime-check image sets DREAM_STUDIO_HOME itself. When --home only filled in
    unset variables it never took effect there, and analytics landed in the image's home.
    The inherited value is restored once the command returns."""
    from interfaces.cli import ds

    decoy = tmp_path / "inherited"
    inherited = {
        "DREAM_STUDIO_HOME": str(decoy),
        # Round 2: `ds render` read this alternate name first, and --home did not set it.
        "DS_DREAM_STUDIO_HOME": str(decoy),
        "DS_HOME": str(decoy),
        "DS_SPOOL_ROOT": str(decoy / "events"),
        "DREAM_STUDIO_DB_PATH": str(decoy / "state" / "studio.db"),
    }
    for key, value in inherited.items():
        monkeypatch.setenv(key, value)
    seen = {}

    def spy(parser, args, source_root, home):
        seen.update({k: os.environ.get(k) for k in inherited})
        return 0

    monkeypatch.setattr(ds, "_run", spy)
    home = (tmp_path / "home").resolve()
    assert ds.main(["--home", str(home), "version"]) == 0
    assert seen == {
        "DREAM_STUDIO_HOME": str(home),
        "DS_DREAM_STUDIO_HOME": str(home),
        "DS_HOME": str(home),
        "DS_SPOOL_ROOT": str(home / "events"),
        "DREAM_STUDIO_DB_PATH": str(home / "state" / "studio.db"),
    }, "an inherited variable beat --home"
    assert {k: os.environ.get(k) for k in inherited} == inherited, "not restored"


def test_render_follows_home_past_an_inherited_alternate_name(tmp_path, monkeypatch):
    """The round-2 finding, at the reader: `ds render` resolves its home from
    DS_DREAM_STUDIO_HOME first, and never receives --home as an argument."""
    from interfaces.cli import ds, ds_render

    monkeypatch.setenv("DS_DREAM_STUDIO_HOME", str(tmp_path / "decoy"))
    seen = {}
    monkeypatch.setattr(ds, "_run", lambda *a: seen.setdefault("home", ds_render._ds_home()) and 0)
    home = (tmp_path / "home").resolve()
    ds.main(["--home", str(home), "version"])
    assert seen["home"] == home


#: Environment names ending in HOME that are the operating system's, not Dream Studio's.
_OS_HOMES = {"HOME", "USERPROFILE"}


def test_every_home_name_production_code_reads_is_one_home_sets():
    """THE NEXT ALIAS FAILS HERE, not in a review. Twice the export missed a name the code
    reads -- first by precedence, then by a spelling (DS_DREAM_STUDIO_HOME) -- so the set
    is checked against what the code actually reads, not against what was remembered."""
    import re
    import subprocess

    from interfaces.cli.ds import home_variables

    files = subprocess.run(
        ["git", "ls-files", "*.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout.split()
    reads = re.compile(
        r"""(?:environ\.get|getenv|environ\[|setdefault)\(?\s*["']([A-Z0-9_]*HOME)["']"""
    )
    names = set()
    for rel in files:
        if rel.startswith(("tests/", "dist/")):
            continue
        text = (REPO_ROOT / rel).read_text(encoding="utf-8", errors="replace")
        names.update(reads.findall(text))
    assert names, "the scan found no reads at all -- the pattern is broken, not the code clean"
    missing = names - _OS_HOMES - set(home_variables(Path("/h")))
    assert not missing, f"--home does not set {sorted(missing)}, which production code reads"


def test_diagnostics_follow_home_not_the_user_directory(tmp_path, monkeypatch):
    """Round 3: `ds --home X project register` wrote diagnostics under the real home,
    because the diagnostics directory spelled `Path.home() / ".dream-studio"` itself and
    never read DREAM_STUDIO_HOME -- the variable --home sets."""
    from core.telemetry.diagnostics import log_diagnostic

    fake_user = tmp_path / "user"
    fake_user.mkdir()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_user))
    monkeypatch.setenv("USERPROFILE", str(fake_user))
    monkeypatch.delenv("DS_DIAGNOSTICS_DIR", raising=False)
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(home))

    log_diagnostic("anomaly", "register_project", context={"probe": True})

    assert list((home / "state" / "diagnostics").glob("*.jsonl")), "not under --home"
    assert [p for p in fake_user.rglob("*") if p.is_file()] == []


#: Every line in the scanned trees (see test_core_and_the_cli_spell_the_home_in_one_place)
#: that may spell ".dream-studio" itself, and why. Keyed by the exact line, so changing one
#: of them means reading this list again.
#:
#: The rule is about the USER's home. A project keeps its own `.dream-studio` directory
#: (standards, gate manifest, local analytics), and an isolated run builds a home on
#: purpose; those are not the home --home decides, and each is listed with that reason.
_MAY_SPELL_THE_HOME = {
    # The live-install protection that must not follow the variable it protects against
    # (recognising the operator's real authority) now goes through
    # core.config.paths.default_home(), and its backups land beside the authority.
    # A directory NAME, not a location.
    (
        "core/gates/hanging_detectors.py",
        '_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".dream-studio"}',
    ): "directory name",
    (
        "core/verified_runs/protected_checks.py",
        '".git", "__pycache__", ".pytest_cache", ".hypothesis", ".dream-studio"',
    ): "project-local directory excluded from the check snapshot",
    (
        "core/verified_runs/provider_container.py",
        '{".git", ".claude", ".dream-studio", "__pycache__", ".pytest_cache", ".hypothesis"}',
    ): "directory name excluded from the provider archive",
    ("core/work_orders/handoff_validate_dryrun.py", 'if ".dream-studio" not in path:'): "path test",
    # A project's own .dream-studio directory.
    (
        "core/projects/standards.py",
        'STANDARDS_PATH = (".dream-studio", "standards.yml")',
    ): "project",
    ("core/projects/standards.py", '(".dream-studio", "pre-push.yaml"),'): "project",
    (
        "core/telemetry/processor.py",
        'db_path=str(repo_root / ".dream-studio" / "data" / "studio.db"),',
    ): "project",
    (
        "interfaces/cli/ds_analytics/main.py",
        'output = project_roots[0] / ".dream-studio" / "analytics" / "dashboard.html"',
    ): "project",
    (
        "interfaces/cli/ds_workflow.py",
        'PROJECT_GATE_MANIFEST = Path(".dream-studio") / "pre-push.yaml"',
    ): "project",
    (
        "interfaces/cli/migrate_files_to_sqlite.py",
        'team_gotchas = BASE_DIR / ".dream-studio" / "team" / "gotchas.yml"',
    ): "repository",
    # A home under an OS home the caller named explicitly, or built on purpose.
    (
        "core/work_orders/storage.py",
        'base = home / ".dream-studio" if home is not None else home_dir()',
    ): "explicit OS home",
    (
        "interfaces/cli/ci_gate.py",
        'dream_studio_home = isolated_home / ".dream-studio"',
    ): "isolated home",
    (
        "interfaces/cli/commands/prove.py",
        'self.ds_home = self.home / ".dream-studio"',
    ): "isolated home",
    (
        "interfaces/cli/runtime_preflight.py",
        'USER_DATA_DIRNAME = ".dream-studio"',
    ): "explicit OS home",
    # runtime/, spool/, emitters/, guardrails/, projections/, control/, scripts/, tools/,
    # integrations/, templates/, packs/ -- the follow-up sweep past core/ and interfaces/
    # (PR #802 built the resolver and the guard; this is the rest of the tracked tree).
    (
        "control/context/repo.py",
        '{".git", "node_modules", ".venv", "__pycache__", ".sessions", ".dream-studio"}',
    ): "directory name",
    (
        "packs/domains/templates/project-standards/hooks/lib/audit.py",
        'audit_path = Path.home() / ".dream-studio" / "audit.jsonl"',
    ): "scaffold template -- copied into a NEW target project (see its own docstring:"
    " 'Copy to hooks/lib/audit.py'); it never runs inside this repo or imports core, so"
    " it cannot read DREAM_STUDIO_HOME and is not the home --home decides",
    (
        "runtime/hooks/enqueue.py",
        'home = os.environ.get("DS_HOME") or os.path.join(os.path.expanduser("~"), ".dream-studio")',
    ): "stdlib-only by design (this file must not import DREAM STUDIO -- see its own"
    " docstring); reads DS_HOME, which --home sets for exactly this reader"
    " (interfaces/cli/ds.py home_variables())",
    # The security ETL scripts ship STANDALONE into a skill directory (the plugin and the
    # self-install projection copy templates/security/ there), where there is no `core`
    # package to import, and importing it would cost pydantic, jsonschema and the event
    # store. etl_home.py is therefore the stdlib mirror of home_dir() -- exactly as
    # runtime/lib/home.py is for hooks -- and is held to the same answer by
    # tests/unit/test_etl_home_parity.py (same precedence, same normalisation, run with
    # `core` blocked). These two lines are its entire spelling of the default; the entry
    # shrinks if the scripts ever import the resolver.
    (
        "templates/security/etl/etl_home.py",
        'USER_DATA_DIRNAME = ".dream-studio"',
    ): "standalone stdlib mirror of home_dir() (ships into a tree with no core); parity-tested",
    (
        "templates/security/etl/etl_home.py",
        "return Path.home() / USER_DATA_DIRNAME",
    ): "standalone stdlib mirror of home_dir() (ships into a tree with no core); parity-tested",
    ("runtime/lib/apps/game_validate.py", 'if ".dream-studio" in normalized:'): "path test",
    (
        "scripts/runtime_state_hash_guard.py",
        'state = home / ".dream-studio" / "state"',
    ): "explicit OS home",
}

#: Trees the rule does not reach: the resolver itself, and cutover planning, which
#: describes the live install on this machine.
_EXEMPT_TREES = ("core/config/paths.py", "core/upgrade/", "runtime/lib/home.py")


#: Every tracked tree the rule reaches. core/ and interfaces/ were PR #802's own scope;
#: the rest is this follow-up -- every other tree found spelling ".dream-studio" by
#: `git ls-files '*.py' | xargs grep -n '\.dream-studio'`.
_SCANNED_TREES = (
    "core/*.py",
    "interfaces/*.py",
    "runtime/*.py",
    "spool/*.py",
    "emitters/*.py",
    "guardrails/*.py",
    "projections/*.py",
    "control/*.py",
    "scripts/*.py",
    "tools/*.py",
    "integrations/*.py",
    "templates/*.py",
    "packs/*.py",
)


def test_core_and_the_cli_spell_the_home_in_one_place():
    """THE NEXT HARDCODED HOME FAILS HERE. Four review rounds each found one more way a
    `--home` command escaped its home. The fourth was `(home or Path.home()) / ".dream-studio"`,
    a shape the first version of this guard -- a pattern for `home() / ".dream-studio"` --
    did not match. So the rule is now the literal itself: every ".dream-studio" in any
    scanned tree (_SCANNED_TREES) is either the resolver's or listed above with its reason.
    Any expression shape is caught, and a new one needs a reason written down."""
    import re
    import subprocess

    literal = re.compile(r"""["']\.dream-studio["']""")
    via_constant = re.compile(r"home\(\)[^#\n]*USER_DATA_DIRNAME")
    files = subprocess.run(
        ["git", "ls-files", *_SCANNED_TREES],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout.split()
    assert len(files) > 100, "the scan found almost nothing -- the listing is broken"
    offenders = []
    for rel in files:
        if rel.startswith(_EXEMPT_TREES):
            continue
        text = (REPO_ROOT / rel).read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            code = line.strip()
            if code.startswith("#") or not (literal.search(code) or via_constant.search(code)):
                continue
            if (rel, code) not in _MAY_SPELL_THE_HOME:
                offenders.append(f"{rel}:{lineno}: {code}")
    assert not offenders, "spell the user's home through core.config.paths.home_dir():\n" + (
        "\n".join(offenders)
    )


def test_every_allowed_spelling_still_exists():
    """An entry whose line is gone is an exemption nobody is using -- remove it, or the list
    stops describing the code."""
    stale = [
        f"{rel}: {code}"
        for (rel, code) in _MAY_SPELL_THE_HOME
        if code
        not in {ln.strip() for ln in (REPO_ROOT / rel).read_text(encoding="utf-8").splitlines()}
    ]
    assert not stale, stale


def test_work_order_storage_follows_home(tmp_path, monkeypatch):
    """Round 4: `ds --home X work-order packet` read a work order from the real home,
    because the storage root was `(home or Path.home()) / ".dream-studio"`."""
    from core.work_orders.storage import default_storage_root

    monkeypatch.delenv("DREAM_STUDIO_WORK_ORDER_ROOT", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "user"))
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(tmp_path / "home"))
    assert default_storage_root() == tmp_path / "home" / "meta" / "work-orders"


def test_runtime_lib_home_matches_core_config_paths(tmp_path, monkeypatch):
    """runtime/lib/home.py is a second copy of home_dir(), kept ONLY because hooks that
    must not import core (runtime/lib/enforcement.py's docstring: 259 ms of pydantic/
    jsonschema/event-store imports, paid inside a hook that blocks Edit/Write/Stop) still
    need the same answer. A copy that drifts from the original defeats the point of having
    one resolver, so this drives both with the same environment and requires agreement --
    both with DREAM_STUDIO_HOME set and with it unset (the ~/.dream-studio default). Neither
    function caches anything, so no reload is needed between the two environments."""
    from core.config import paths as core_paths
    from runtime.lib import home as runtime_home

    monkeypatch.setenv("DREAM_STUDIO_HOME", str(tmp_path / "scratch-home"))
    assert runtime_home.home_dir() == core_paths.home_dir()
    assert runtime_home.state_dir() == core_paths.home_dir() / "state"

    monkeypatch.delenv("DREAM_STUDIO_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "os-home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "os-home"))
    assert runtime_home.home_dir() == core_paths.home_dir()

    # Run from a self-installed app: the venv records the home it was installed into
    # (APP_HOME_MARKER under sys.prefix). Hooks run that venv's python with no --home, so
    # the stdlib copy must find the same home, or the edit guard reads the default home.
    import sys

    prefix = tmp_path / "app-venv"
    prefix.mkdir()
    (prefix / core_paths.APP_HOME_MARKER).write_text(
        str(tmp_path / "installed-home") + "\n", encoding="utf-8"
    )
    monkeypatch.setattr(sys, "prefix", str(prefix))
    assert core_paths.home_dir() == tmp_path / "installed-home"
    assert runtime_home.home_dir() == core_paths.home_dir()


def test_hook_writes_under_dream_studio_home_not_the_os_home(tmp_path, monkeypatch):
    """Behavioral proof for one entry hook, end to end. `emitters/claude_code/run.py`'s
    `_should_nag_this_session` used to read USERPROFILE/HOME directly (round 5, this
    sweep): with DREAM_STUDIO_HOME unset it agreed with home_dir() by accident, so the
    defect was invisible until a caller set DREAM_STUDIO_HOME without also being routed
    through `ds --home` (which sets USERPROFILE/HOME's sibling DS_HOME too, masking it).
    Here HOME/USERPROFILE point at a directory the hook must never write into."""
    from emitters.claude_code import run as ds_run

    fake_os_home = tmp_path / "not-the-dream-studio-home"
    fake_os_home.mkdir()
    scratch_home = tmp_path / "scratch-home"

    monkeypatch.setenv("HOME", str(fake_os_home))
    monkeypatch.setenv("USERPROFILE", str(fake_os_home))
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(scratch_home))

    assert ds_run._should_nag_this_session({"session_id": "probe-session"}) is True

    marker = scratch_home / "state" / ".nagged-probe-session"
    assert marker.is_file(), "the nag marker did not land under DREAM_STUDIO_HOME"
    assert [
        p for p in fake_os_home.rglob("*") if p.is_file()
    ] == [], "the hook leaked a write into the OS home instead of DREAM_STUDIO_HOME"

    # A second call within the same session must not nag again.
    assert ds_run._should_nag_this_session({"session_id": "probe-session"}) is False
