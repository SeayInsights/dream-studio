from __future__ import annotations

from pathlib import Path

import pytest

from core.release.repo_publication_readiness import (
    build_repo_publication_readiness,
    validate_repo_publication_readiness,
)


def test_publication_readiness_accepts_current_repo_public_boundary() -> None:
    packet = build_repo_publication_readiness(Path(__file__).resolve().parents[2])

    assert packet["current_tracked_tree_publication_safe"] is True
    assert packet["git_history_publication_safe"] is True
    assert packet["secret_scan_findings"] == 0
    assert packet["apache_2_license_consistent"] is True
    assert packet["readme_current_product_framing"] is True
    assert packet["prd_current_product_authority"] is True
    assert validate_repo_publication_readiness(packet) == []


def test_publication_readiness_blocks_legacy_runtime_artifact_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "LICENSE").write_text("Apache License\nVersion 2.0\n", encoding="utf-8")
    (repo / "README.md").write_text(
        "Apache-2.0 local-first AI orchestration adapter surfaces "
        "SQLite-backed authority Publication Boundary",
        encoding="utf-8",
    )
    prd = repo / "docs" / "product" / "dream-studio-prd.md"
    prd.parent.mkdir(parents=True)
    prd.write_text(
        "Status: current public product authority\n"
        "local-first AI orchestration\n"
        "Authority Model\n"
        "Secure Production Readiness\n"
        "Publication Boundary\n"
        "Human Approval Boundaries\n",
        encoding="utf-8",
    )

    packet = build_repo_publication_readiness(
        repo,
        tracked_files=["core/app.py", ".dream-studio/state/studio.db"],
        history_paths=["backups/studio.db.2026-05-06.bak"],
        ignored_status={
            "schema": "dream_studio.repo_publication.ignored_file_audit.v1",
            "untracked_file_count": 0,
            "untracked_publication_risk": False,
            "untracked_publication_risk_findings": [],
            "ignored_boundary_ok": True,
        },
    )

    assert packet["current_tracked_tree_publication_safe"] is False
    assert packet["git_history_publication_safe"] is False
    assert "current_tracked_tree_not_publication_safe" in validate_repo_publication_readiness(
        packet
    )
    assert "git_history_not_publication_safe" in validate_repo_publication_readiness(packet)


def test_publication_readiness_reports_secret_rule_without_value(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "LICENSE").write_text("Apache License\nVersion 2.0\n", encoding="utf-8")
    (repo / "README.md").write_text(
        "Apache-2.0 local-first AI orchestration adapter surfaces "
        "SQLite-backed authority Publication Boundary",
        encoding="utf-8",
    )
    prd = repo / "docs" / "product" / "dream-studio-prd.md"
    prd.parent.mkdir(parents=True)
    prd.write_text(
        "Status: current public product authority\n"
        "local-first AI orchestration\n"
        "Authority Model\n"
        "Secure Production Readiness\n"
        "Publication Boundary\n"
        "Human Approval Boundaries\n",
        encoding="utf-8",
    )
    secret_file = repo / "example.env"
    # WO ed3aa5db: the pub scan now uses the canonical strict openai pattern (sk- + 32+),
    # matching real key length; a realistic-length fixture key exercises it (24 chars was an
    # artificially short key the former looser rule caught).
    secret_file.write_text("OPENAI_API_KEY=sk-" + ("a" * 40), encoding="utf-8")

    packet = build_repo_publication_readiness(
        repo,
        tracked_files=["README.md", "LICENSE", "docs/product/dream-studio-prd.md", "example.env"],
        history_paths=[],
        ignored_status={
            "schema": "dream_studio.repo_publication.ignored_file_audit.v1",
            "untracked_file_count": 0,
            "untracked_publication_risk": False,
            "untracked_publication_risk_findings": [],
            "ignored_boundary_ok": True,
        },
    )

    assert packet["secret_scan_findings"] == 1
    assert packet["secret_scan_finding_refs"][0]["rule"] == "openai_api_key"
    assert packet["secret_scan_finding_refs"][0]["value_printed"] is False


_IGNORED_CLEAN = {
    "schema": "dream_studio.repo_publication.ignored_file_audit.v1",
    "untracked_file_count": 0,
    "untracked_publication_risk": False,
    "untracked_publication_risk_findings": [],
    "ignored_boundary_ok": True,
}


def _scan_one_file(tmp_path: Path, name: str, text: str | bytes) -> dict:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "LICENSE").write_text("Apache License\nVersion 2.0\n", encoding="utf-8")
    (repo / "README.md").write_text(
        "Apache-2.0 local-first AI orchestration adapter surfaces "
        "SQLite-backed authority Publication Boundary",
        encoding="utf-8",
    )
    prd = repo / "docs" / "product" / "dream-studio-prd.md"
    prd.parent.mkdir(parents=True)
    prd.write_text(
        "Status: current public product authority\n"
        "local-first AI orchestration\n"
        "Authority Model\n"
        "Secure Production Readiness\n"
        "Publication Boundary\n"
        "Human Approval Boundaries\n",
        encoding="utf-8",
    )
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        (repo / name).write_bytes(text)
    else:
        (repo / name).write_text(text, encoding="utf-8")
    return build_repo_publication_readiness(
        repo, tracked_files=[name], history_paths=[], ignored_status=_IGNORED_CLEAN
    )


@pytest.mark.parametrize(
    "path_text",
    [
        "C:\\Users\\Jordan\\.claude\\settings.json",
        "C:/Users/Jordan/builds/project",
        '"C:\\\\Users\\\\Jordan\\\\.claude"',
        # the one-letter and two-letter stand-ins this repo used to carry: a name that is
        # not the documented placeholder is indistinguishable from a real account name
        "C:\\Users\\x\\.claude-seay",
        "C:\\Users\\me\\.dream-studio",
    ],
)
def test_a_real_operator_path_is_still_refused(tmp_path: Path, path_text: str) -> None:
    packet = _scan_one_file(tmp_path, "notes.md", f"config lives at {path_text}\n")

    assert packet["current_tracked_tree_publication_safe"] is False
    assert packet["private_content_findings"] == [
        {
            "path": "notes.md",
            "finding_type": "private_content",
            "rule": "operator_absolute_path",
            "value_printed": False,
        }
    ]
    assert "current_tracked_tree_not_publication_safe" in validate_repo_publication_readiness(
        packet
    )
    assert "Jordan" not in str(packet)


@pytest.mark.parametrize(
    "path_text",
    [
        "C:\\Users\\Example\\.claude\\settings.json",
        "C:/Users/Example/builds/project",
        "C:\\Users\\<you>\\.claude",
        "C:/Users/<given name>/.codex/config.toml",
        "C:/Users/Example User/.codex/config.toml",
        "see C:\\Users\\Example. for the layout",
        "D:\\Users\\Example\\.claude",
        "\\\\HOST\\C$\\Users\\Example\\.claude",
        "/mnt/c/Users/Example/.claude",
        "/c/Users/<you>/.claude",
        "/Users/Example/.claude",
        "/home/<you>/.claude",
        # a CI runner and a container account are not anyone's machine
        "/home/runner/work/repo",
        "/home/developer/.claude",
        # not an account directory at all
        "src/home/models/user.py and https://example.com/home/page",
    ],
)
def test_the_documented_placeholder_path_is_accepted(tmp_path: Path, path_text: str) -> None:
    packet = _scan_one_file(tmp_path, "notes.md", f"config lives at {path_text}\n")

    assert packet["private_content_findings"] == []
    assert packet["current_tracked_tree_publication_safe"] is True


@pytest.mark.parametrize(
    "name",
    [
        "rust/ds-golden/src/lib.rs",
        "scripts/install.sh",
        "web/src/app.ts",
        "src/Program.cs",
        "rust/Cargo.lock",
        "Makefile",
        "Dockerfile",
        "bin/launch",
        "docs/NOTES",
        "data/config.xml",
        "build.gradle",
        "a/b/c/d/deep.rs",
    ],
)
def test_a_real_operator_path_in_any_tracked_text_file_is_refused(
    tmp_path: Path, name: str
) -> None:
    """Whether a file is scanned is a property of its bytes, not of its suffix: the scanner
    read fifteen suffixes, so a real home path in a Rust, shell, TypeScript, C#, lock or
    extension-less file shipped unseen -- the repository's 192 Rust files among them."""

    packet = _scan_one_file(tmp_path, name, 'let home = r"C:\\Users\\Jordan\\repo";\n')

    assert packet["current_tracked_tree_publication_safe"] is False
    assert [item["path"] for item in packet["private_content_findings"]] == [name]
    assert "Jordan" not in str(packet)


def test_a_utf16_text_file_is_scanned_and_a_binary_file_is_not(tmp_path: Path) -> None:
    path_text = "config lives at C:\\Users\\Jordan\\.claude\n"

    utf16 = _scan_one_file(tmp_path / "a", "notes.log", path_text.encode("utf-16"))
    assert utf16["current_tracked_tree_publication_safe"] is False

    # a NUL byte, or bytes that are not UTF-8, make it a binary: no text to read a path from
    nul = _scan_one_file(tmp_path / "b", "blob.dat", b"\x00\x01" + path_text.encode("utf-8"))
    assert nul["private_content_findings"] == []
    invalid = _scan_one_file(tmp_path / "c", "blob.bin", b"\xfa\xfb" + path_text.encode())
    assert invalid["private_content_findings"] == []


@pytest.mark.parametrize(
    "path_text",
    [
        # another drive
        "D:\\Users\\Jordan\\.claude",
        "z:/users/jordan/builds",
        # UNC admin share, in every separator and escaping
        "\\\\HOST\\C$\\Users\\Jordan\\.claude",
        "//HOST/C$/Users/Jordan/.claude",
        '"\\\\\\\\HOST\\\\C$\\\\Users\\\\Jordan"',
        # a WSL share
        "\\\\wsl$\\Ubuntu\\home\\jordan\\.claude",
        "\\\\wsl.localhost\\Ubuntu\\home\\jordan",
        # POSIX spellings of the same account
        "/mnt/c/Users/Jordan/.claude",
        "/mnt/c/users/jordan",
        "/c/Users/Jordan/.claude",
        "/Users/Jordan/.claude",
        "/home/jordan/.claude",
        "cd /home/jordan",
        "HOME=/Users/jordan",
        # URL-encoded and escaped
        "C%3A%5CUsers%5CJordan%5C.claude",
        "C%3A%2FUsers%2FJordan",
        "c%3a%5cusers%5cjordan",
        r"C:\u005cUsers\u005cJordan",
        r"C\x3a\x5cUsers\x5cJordan",
        # placeholder look-alikes: only the documented placeholders are exempt
        "C:\\Users\\example\\.claude",
        "C:\\Users\\EXAMPLE\\.claude",
        "C:\\Users\\Example-Jordan\\.claude",
        "C:\\Users\\Example.Jordan\\.claude",
        "C:\\Users\\Examples\\.claude",
        "C:\\Users\\Example Jordan\\.claude",
        "C:\\Users\\<jordan\\.claude",
        "C:\\Users\\<jordan>x\\.claude",
        "/home/example/.claude",
        "/Users/Example-Jordan/.claude",
        "c:\\users\\example user\\x",
    ],
)
def test_every_spelling_of_a_real_operator_path_is_refused(tmp_path: Path, path_text: str) -> None:
    packet = _scan_one_file(tmp_path, "notes.md", f"config lives at {path_text}\n")

    assert packet["current_tracked_tree_publication_safe"] is False
    assert packet["private_content_findings"] == [
        {
            "path": "notes.md",
            "finding_type": "private_content",
            "rule": "operator_absolute_path",
            "value_printed": False,
        }
    ]
    assert "jordan" not in str(packet).lower()
