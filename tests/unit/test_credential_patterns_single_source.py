"""WO ed3aa5db — credential detection has ONE source, and the scanners share an exclusion
policy so they cannot drift.

core/gates/credential_patterns.py is the single source for the CI secret scanner
and the repository publication scan.
"""

from __future__ import annotations

from pathlib import Path

from core.gates import credential_patterns as src
from core.gates import secret_scan
from core.release import repo_publication_readiness as pub


def test_single_source_and_no_pub_self_trip(tmp_path: Path):
    # 1. Every surface derives credential detection from the single source — no local copies.
    assert secret_scan._PATTERNS is src.CREDENTIAL_PATTERNS
    assert secret_scan._EXCLUDED_PATH_SUBSTRINGS is src.SCANNER_EXCLUDED_PATH_SUBSTRINGS
    assert pub.SECRET_CONTENT_RULES == tuple(src.CREDENTIAL_PATTERNS.items())

    # 2. Shared exclusion policy: the pub content scanner skips pattern-definition files and
    #    the OTHER scanner's test fixtures (it used to self-trip on the PEM header literal in
    #    tests/unit/test_security_baseline.py).
    assert pub._skip_secret_scan_path("tests/unit/test_security_baseline.py") is True
    assert pub._skip_secret_scan_path("core/gates/secret_scan.py") is True
    assert pub._skip_secret_scan_path("core/gates/credential_patterns.py") is True
    assert pub._skip_secret_scan_path("core/some/other_module.py") is False

    # 3. End-to-end: a PEM literal at an excluded fixture path is skipped, but the SAME literal
    #    at a normal path still fires — the exclusion narrows noise without weakening detection.
    # security-scan: a PEM marker asserted against the pattern that detects it; no key material
    pem = "-----BEGIN RSA PRIVATE KEY-----"
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_security_baseline.py").write_text(
        f'x = "{pem}"', encoding="utf-8"
    )
    (tmp_path / "leak.py").write_text(f'x = "{pem}"', encoding="utf-8")

    findings = pub._content_findings(tmp_path, ["tests/unit/test_security_baseline.py", "leak.py"])
    secret_paths = [f["path"] for f in findings if f["finding_type"] == "secret_pattern"]
    assert secret_paths == ["leak.py"], findings
