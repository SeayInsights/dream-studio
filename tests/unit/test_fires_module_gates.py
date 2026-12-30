"""Fires-tests for the gate modules that no manifest names but that refuse on their own.

A module in `core/gates` that can be run (`if __name__ == "__main__"`) is a guard. Several of them
were tested only through an inner function (`find_unpaired_migrations`, `audit_claims`,
`problems`) or by replacing their verdict with a stub, so the exit status the caller reads (the
return code of `main()`, or the process exit code of `py -m core.gates.<module>`) could be
disabled with every test still green. Each test below plants the violation in a temporary tree and
reads the answer the way the caller does:

* cutover_counts              main() over a copy of the two documents with one stale figure
* migration_rollback_pairing  the module run as a script over a tree with an unpaired migration
* pre_push                    `py -m core.gates.pre_push` over a manifest holding a failing gate
* secret_scan                 main() over a git repository whose tracked file holds a credential
* unverified_claims           `py -m core.gates.unverified_claims` over an uncited absence

Everything is built under `tmp_path`; the home is a temporary directory, so no gate event is
written into a real spool.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]


def _env(tmp_path: Path) -> dict[str, str]:
    """An environment that cannot reach the operator's home or any spool."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DS_", "DREAM_STUDIO_"))}
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env["DREAM_STUDIO_HOME"] = str(home / ".dream-studio")
    env["HOME"] = env["USERPROFILE"] = str(home)
    env["PYTHONPATH"] = str(REPO)
    return env


def _run(args: list[str], *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=True,
    )
    return done.stdout


# --- cutover_counts -----------------------------------------------------------------------------


def test_cutover_counts_main_exits_one_for_a_document_stating_a_stale_figure(
    tmp_path, monkeypatch, capsys
):
    from core.gates import cutover_counts as cc

    for name in cc.DOCUMENTS:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / name, tmp_path / name)
    shutil.copytree(
        REPO / "rust",
        tmp_path / "rust",
        dirs_exist_ok=True,
        ignore=lambda _dir, names: [
            n for n in names if n in {"target", "src", "tests", "fixtures"}
        ],
    )

    # `main()` reads the repository's own documents: point it at the copy, nothing else. The real
    # `problems` still decides, and `main` still turns its answer into the exit status.
    real_problems = cc.problems
    monkeypatch.setattr(cc, "problems", lambda: real_problems(tmp_path))

    assert cc.main([]) == 0, "the copy must agree with the code before it is made stale"
    capsys.readouterr()

    readme = tmp_path / "rust" / "README.md"
    text = readme.read_text(encoding="utf-8")
    counts = cc.compute()
    marker = f"<!-- cc:leaves -->{counts['leaves']}<!-- /cc -->"
    assert marker in text, "the README no longer states the leaf count in a marker"
    readme.write_text(
        text.replace(marker, f"<!-- cc:leaves -->{counts['leaves'] + 1}<!-- /cc -->", 1),
        encoding="utf-8",
    )

    assert cc.main([]) == 1
    err = capsys.readouterr().err
    assert "rust/README.md: stated counts differ from the code" in err


# --- migration_rollback_pairing -----------------------------------------------------------------


def test_migration_rollback_pairing_exits_one_for_an_unpaired_forward_migration(tmp_path):
    """The module is stdlib-only and finds its directories from its own path, so a copy of it
    inside a temporary `core/gates/` is judged against a temporary `core/event_store/`."""
    gates = tmp_path / "core" / "gates"
    gates.mkdir(parents=True)
    script = gates / "migration_rollback_pairing.py"
    shutil.copy(REPO / "core" / "gates" / "migration_rollback_pairing.py", script)
    migrations = tmp_path / "core" / "event_store" / "migrations"
    (migrations / "rollback").mkdir(parents=True)
    for name in ("153_grandfathered.sql", "154_paired.sql", "155_unpaired.sql"):
        (migrations / name).write_text("SELECT 1;\n", encoding="utf-8")
    (migrations / "rollback" / "154_undo.sql").write_text("SELECT 1;\n", encoding="utf-8")

    done = _run(["-I", str(script)], cwd=tmp_path, env=_env(tmp_path))
    assert done.returncode == 1, done.stdout + done.stderr
    assert "MISSING rollback for: 155_unpaired.sql" in done.stdout
    assert "154_paired.sql" not in done.stdout and "153_grandfathered.sql" not in done.stdout

    (migrations / "rollback" / "155_undo.sql").write_text("SELECT 1;\n", encoding="utf-8")
    assert _run(["-I", str(script)], cwd=tmp_path, env=_env(tmp_path)).returncode == 0


# --- pre_push -----------------------------------------------------------------------------------


def test_pre_push_runner_exits_one_and_reports_fail_for_a_manifest_holding_a_failing_gate(
    tmp_path,
):
    def manifest(gates: list[dict]) -> Path:
        path = tmp_path / "manifest.yaml"
        path.write_text(yaml.safe_dump({"name": "planted", "version": 1, "gates": gates}), "utf-8")
        return path

    def gate(gate_id: str, code: str) -> dict:
        return {"id": gate_id, "command": [sys.executable, "-c", code], "fail_hint": "planted"}

    project = tmp_path / "project"
    project.mkdir()
    env = _env(tmp_path)

    def runner(path: Path) -> subprocess.CompletedProcess:
        return _run(
            ["-m", "core.gates.pre_push", "--repo", str(project), "--manifest", str(path)],
            cwd=REPO,
            env=env,
        )

    passing = runner(manifest([gate("quiet-one", "pass"), gate("quiet-two", "pass")]))
    assert passing.returncode == 0, passing.stdout + passing.stderr
    assert "Overall: PASS" in passing.stdout

    failing = runner(
        manifest(
            [
                gate("quiet-one", "pass"),
                gate("planted-failure", "raise SystemExit(3)"),
                gate("never-reached", "print('ran')"),
            ]
        )
    )
    assert failing.returncode == 1, failing.stdout + failing.stderr
    assert "[FAIL] planted-failure" in failing.stdout
    assert "Overall: FAIL" in failing.stdout
    assert "never-reached" not in failing.stdout, "the first failure must stop the run"


# --- secret_scan --------------------------------------------------------------------------------


def _credential() -> str:
    """An access-key-shaped string built at run time, so no source line holds one."""
    return "AK" + "IA" + "B" * 16


def _repository_holding(tmp_path: Path, name: str, text: str) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / name).write_text(text, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def test_secret_scan_main_exits_one_for_a_tracked_file_holding_a_credential(
    tmp_path, monkeypatch, capsys
):
    from core.gates import secret_scan

    root = _repository_holding(tmp_path, "settings.py", "TOKEN = 'nothing secret here'\n")
    monkeypatch.setattr(secret_scan, "REPO_ROOT", root)
    assert secret_scan.main([]) == 0
    capsys.readouterr()

    (root / "settings.py").write_text(f"TOKEN = '{_credential()}'\n", encoding="utf-8")
    _git(root, "add", "-A")
    assert secret_scan.main([]) == 1
    out = capsys.readouterr().out
    assert "[aws_access_key_id]" in out and "settings.py" in out
    assert _credential() not in out, "a finding must never print the credential"


def test_secret_scan_history_exits_one_for_a_credential_committed_and_then_deleted(
    tmp_path, monkeypatch, capsys
):
    from core.gates import secret_scan

    root = _repository_holding(tmp_path, "settings.py", f"TOKEN = '{_credential()}'\n")
    (root / "settings.py").write_text("TOKEN = None\n", encoding="utf-8")
    _git(root, "commit", "-q", "-am", "remove it")
    monkeypatch.setattr(secret_scan, "REPO_ROOT", root)

    assert secret_scan.main([]) == 0, "the working tree no longer holds it"
    capsys.readouterr()
    assert secret_scan.main(["--history"]) == 1
    assert "[aws_access_key_id]" in capsys.readouterr().out


def test_secret_scan_main_exits_two_when_git_cannot_read_the_repository(
    tmp_path, monkeypatch, capsys
):
    from core.gates import secret_scan

    not_a_repository = tmp_path / "plain"
    not_a_repository.mkdir()
    monkeypatch.setattr(secret_scan, "REPO_ROOT", not_a_repository)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    assert secret_scan.main([]) == 2
    assert "could not run" in capsys.readouterr().out


# --- unverified_claims --------------------------------------------------------------------------


def test_unverified_claims_exits_one_for_a_document_asserting_an_uncited_absence(tmp_path):
    env = _env(tmp_path)
    document = tmp_path / "pr-body.md"
    document.write_text("No gate covers the gitignore trap.\n", encoding="utf-8")
    done = _run(["-m", "core.gates.unverified_claims", str(document)], cwd=REPO, env=env)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "No gate covers the gitignore trap." in done.stdout

    document.write_text(
        "No gate covers the gitignore trap: `git grep -n gitignore canonical/` -> 0 hits.\n",
        encoding="utf-8",
    )
    done = _run(["-m", "core.gates.unverified_claims", str(document)], cwd=REPO, env=env)
    assert done.returncode == 0, done.stdout + done.stderr


def test_unverified_claims_staged_exits_one_for_a_commit_message_asserting_an_uncited_absence(
    tmp_path,
):
    env = _env(tmp_path)
    root = _repository_holding(tmp_path, "readme.txt", "base\n")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    (root / "readme.txt").write_text("changed\n", encoding="utf-8")
    _git(root, "commit", "-q", "-am", "This mechanism has no caller and is not wired to anything.")

    done = _run(["-m", "core.gates.unverified_claims", "--staged"], cwd=root, env=env)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "no caller" in done.stdout


@pytest.fixture(autouse=True)
def _no_inherited_git_environment(monkeypatch):
    """A hook running this suite sets GIT_DIR and friends; the temporary repositories need none."""
    for name in [n for n in os.environ if n.startswith("GIT_") and n != "GIT_CEILING_DIRECTORIES"]:
        monkeypatch.delenv(name, raising=False)
