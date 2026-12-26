"""R4 — automated security baseline: scheduled secret scan + single-source lint pin.

The scheduled workflow (.github/workflows/security-baseline.yml) runs the native
full-history secret scanner on a cron; the linter/format pin has exactly one source
(runtime/config/release-gates/flake8-baseline.txt) read by BOTH pre-push and CI. See
core/gates/secret_scan.py and docs/operations/lint-format-baseline-policy.md.
"""

from __future__ import annotations

from pathlib import Path


from core.gates.secret_scan import find_secrets

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "security-baseline.yml"
PRE_PUSH = REPO / "canonical" / "policies" / "pre-push.yaml"
CI = REPO / ".github" / "workflows" / "ci.yml"
BASELINE = REPO / "runtime" / "config" / "release-gates" / "flake8-baseline.txt"


def test_secret_scanner_detects_high_confidence_credentials():
    assert find_secrets("k = 'AKIA" + "A" * 16 + "'")[0]["rule"] == "aws_access_key_id"
    assert find_secrets("t=ghp_" + "a" * 36)[0]["rule"] == "github_token"
    # security-scan: a PEM marker asserted against the baseline scanner; no key material
    assert find_secrets("-----BEGIN RSA PRIVATE KEY-----")[0]["rule"] == "private_key_block"
    # The redacted match never contains the full credential.
    finding = find_secrets("t=ghp_" + "a" * 36)[0]
    assert "a" * 36 not in finding["match"]


def test_secret_scanner_no_false_positives_or_pragma_waives():
    assert find_secrets("def f(): return 42") == []
    assert find_secrets("comment about AKIA prefixes") == []
    # An inline pragma waives a line.
    assert find_secrets("token = ghp_" + "a" * 36 + "  # allowlist secret") == []
    # Rule/template files are excluded by path.
    # security-scan: a PEM marker asserted against the baseline scanner; no key material
    assert find_secrets("-----BEGIN RSA PRIVATE KEY-----", source="templates/security/x.j2") == []


def test_scan_history_parses_diff_and_honors_path_exclusion(monkeypatch):
    """scan_history tracks commit + file across the git-log diff, scans added lines, and
    skips excluded paths."""
    from core.gates import secret_scan

    # security-scan: a PEM marker asserted against the baseline scanner; no key material
    fake = "\n".join(
        [
            "a" * 40,  # commit hash line
            "+++ b/src/app.py",
            "+token = ghp_" + "a" * 36,  # secret in a real file → found
            "+++ b/templates/security/rules.j2",
            "+-----BEGIN RSA PRIVATE KEY-----",  # excluded path → ignored
        ]
    )
    monkeypatch.setattr(secret_scan, "_git", lambda args: fake)
    findings = secret_scan.scan_history()
    assert len(findings) == 1
    assert findings[0]["rule"] == "github_token"
    assert findings[0]["source"] == "src/app.py@" + "a" * 12


def test_main_exit_codes_and_fail_closed(monkeypatch, capsys):
    """main: 0 = clean, 1 = credentials found, 2 = scan could not run (fail CLOSED)."""
    from core.gates import secret_scan

    monkeypatch.setattr(secret_scan, "scan_tree", lambda: [])
    assert secret_scan.main([]) == 0

    monkeypatch.setattr(
        secret_scan, "scan_tree", lambda: [{"rule": "x", "match": "…", "source": "f"}]
    )
    assert secret_scan.main([]) == 1

    # A git failure must NOT read as "no credentials found" — it fails closed with exit 2.
    def _boom():
        raise secret_scan.SecretScanError("git missing")

    monkeypatch.setattr(secret_scan, "scan_tree", _boom)
    assert secret_scan.main([]) == 2
    assert "could not run" in capsys.readouterr().out


def test_git_helper_fails_closed_on_error(monkeypatch):
    """_git raises SecretScanError on a non-zero git exit instead of returning ''."""
    import subprocess

    from core.gates import secret_scan

    class _R:
        returncode = 128
        stdout = ""
        stderr = "fatal: not a git repository"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _R())
    import pytest

    with pytest.raises(secret_scan.SecretScanError):
        secret_scan._git(["log"])
