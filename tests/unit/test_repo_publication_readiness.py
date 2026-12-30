from __future__ import annotations

import time
from pathlib import Path

import pytest

from core.release.repo_publication_readiness import (
    build_repo_publication_readiness,
    operator_path_in,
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
        "/Users/<name>/.claude",
        "C:\\Users\\Example\\",
        "\\\\HOST\\D$\\Users\\Example\\x",
        # a CI runner and a container account are not anyone's machine
        "/home/runner/work/repo",
        "/home/developer/.claude",
        "/home/Runner/work",  # the allowlist is compared in lower case
        "HOME=/home/ubuntu",
        # not an account directory at all: each exemption of the POSIX shapes has its case
        "src/home/models/user.py and https://example.com/home/page",
        "a/home/b and a/Users/b and a/c/Users/b",  # inside a longer path
        "./home/x and ../Users/x",  # relative
        "https://example.com/users/me and https://people.example.edu/~jordan/x",  # web paths
        "https://home/page and http://users/x",  # a host named like a root, not a path
        "<tmp>/HOME/Mixed",  # under a placeholder
        "C:/home/state/studio.db",  # drive-rooted, not an account
        "~/.claude and ~root/x and ~user/x",  # no person named
        "GET /api/users/{id} and /users/{id}",  # a route with a template, not a name
        "C:\\Users\\Example for details",  # a sentence
        "C:\\Users\\Example. Then the next sentence",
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


def test_a_utf16_text_file_is_scanned_and_a_nul_binary_file_is_not(tmp_path: Path) -> None:
    path_text = "config lives at C:\\Users\\Jordan\\.claude\n"

    utf16 = _scan_one_file(tmp_path / "a", "notes.log", path_text.encode("utf-16"))
    assert utf16["current_tracked_tree_publication_safe"] is False

    # a NUL byte that is not wide text makes it a binary: no text to read a path from. Bytes that
    # are not UTF-8 do not: that is a Latin-1 file, scanned (test_text_in_any_encoding_is_scanned)
    nul = _scan_one_file(tmp_path / "b", "blob.dat", b"\x00\x01" + path_text.encode("utf-8"))
    assert nul["private_content_findings"] == []
    invalid = _scan_one_file(tmp_path / "c", "blob.bin", b"\xfa\xfb" + path_text.encode())
    assert invalid["current_tracked_tree_publication_safe"] is False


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
        # a placeholder is accepted only as the whole account component
        "C:\\Users\\Example Jordan",
        "C:\\Users\\Example Maria Garcia\\x",
        "C:\\Users\\Example User Jordan\\x",
        "C:\\Users\\Example\\..\\Jordan",
        "C:/Users/Example/../Jordan",
        "C%3A%5CUsers%5CExample%5C..%5CJordan",
        "C:\\Users\\Example\\Users\\Jordan",
        "C:\\Users\\<you> Jordan\\x",
        "C:\\Users\\Example..\\x",
        "/home/Example Jordan/x",
        # a Windows mount is judged like a Windows path: no CI-account allowlist
        "/mnt/c/Users/user/x",
        "/c/Users/runner",
        "/cygdrive/c/Users/ubuntu",
        "/mnt/wsl/home/node",
        "/Users/runner/work",
        # a path begins wherever a separator boundary does
        "-L/home/Jordan/lib",
        "-I/Users/Jordan/inc",
        "-o/home/jordan/out",
        "PATH=/usr/bin:/home/Jordan/bin",
        "ssh://host/home/Jordan/x",
        "sftp://user@host/home/Jordan/x",
        "file:///home/Jordan/x",
        "file://host/Users/Jordan/x",
        '"/home/jordan"',
        "(/Users/jordan)",
        "`/Users/jordan`",
        "x=/home/jordan",
        # more roots
        "/cygdrive/c/Users/Jordan",
        "/Volumes/Macintosh HD/Users/Jordan",
        "/System/Volumes/Data/Users/Jordan",
        "/var/home/Jordan",
        "/data/home/Jordan",
        "/mnt/wsl/home/Jordan",
        "/mnt/d/users/Jordan",
        "/USERS/Jordan",
        "/users/Jordan",
        "/Home/Jordan",
        "/HOME/JORDAN",
        "C:\\Documents and Settings\\Jordan",
        "c:\\documents and settings\\jordan",
        "\\\\?\\UNC\\HOST\\C$\\Users\\Jordan",
        "\\\\?\\C:\\Users\\Jordan",
        "\\\\HOST\\D$\\Users\\Jordan",
        "smb://host/E$/Users/Jordan",
        "\\\\wsl$\\Ubuntu\\mnt\\c\\Users\\Jordan",
        "file:///C:/Users/Jordan",
        "pathC:\\Users\\Jordan\\x",  # a letter before the drive is not a URL scheme
        "xC:/Users/Jordan",
        "~jordan/x",
        "cd ~jordan/work",
        # escapes, decoded to a fixed point
        "C:&#92;Users&#92;Jordan",
        "C&#x3a;&#x5C;Users&#x5c;Jordan",
        "C:&bsol;Users&bsol;Jordan",
        r"C:\u{5c}Users\u{5c}Jordan",
        r"C:\u{005C}Users\u{5C}Jordan",
        r"C:\134Users\134Jordan",
        r"C:\U0000005cUsers\U0000005cJordan",
        r"C:\u005cUsers\u005cJordan",
        "C%253A%255CUsers%255CJordan",
        "C%25253A%25255CUsers%25255CJordan",
        "C%3A%5CUsers%5CJordan",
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


_ALLOWLISTED = ["runner", "ubuntu", "vscode", "node", "user", "app", "developer"]
_WINDOWS_SHAPES = [
    "C:\\Users\\{n}\\x",
    "D:/Users/{n}/x",
    "\\\\HOST\\C$\\Users\\{n}\\x",
    "\\\\HOST\\D$\\Users\\{n}\\x",
    "\\\\wsl$\\Ubuntu\\home\\{n}",
    "/mnt/c/Users/{n}/x",
    "/mnt/c/users/{n}",
    "/c/Users/{n}",
    "/cygdrive/c/Users/{n}",
    "/mnt/wsl/home/{n}",
    "/Volumes/Macintosh HD/Users/{n}",
    "/System/Volumes/Data/Users/{n}",
    "/var/home/{n}",
    "/data/home/{n}",
    "/Users/{n}",
    "C:\\Documents and Settings\\{n}",
]


@pytest.mark.parametrize("name", _ALLOWLISTED)
def test_the_ci_account_allowlist_covers_only_a_posix_home(name: str) -> None:
    """A runner, container or generic account is accepted under /home only; the same name under
    every Windows shape, mount and root is a person's directory, and refused."""

    for spelling in (name, name.upper(), name.title()):
        assert not operator_path_in(f"/home/{spelling}/work"), spelling
        assert not operator_path_in(f"cd /home/{spelling}"), spelling
    for shape in _WINDOWS_SHAPES:
        assert operator_path_in(shape.format(n=name)), shape
        assert operator_path_in(shape.format(n=name.upper())), shape


def test_a_name_is_refused_when_only_its_decoded_spelling_carries_the_path() -> None:
    assert operator_path_in("C%3A%5CUsers%5CJordan")
    assert operator_path_in("C&#58;&#92;Users&#92;Jordan")
    assert operator_path_in("see \\u{43}:\\u{5c}Users\\u{5c}Jordan")
    # every layer is peeled: percent over entity over escape
    assert operator_path_in("C%26%2358%3B%26%2392%3BUsers%26%2392%3BJordan")
    assert not operator_path_in("C%3A%5CUsers%5CExample%5C.claude")
    # decoding adds a spelling; it never removes the one that was written
    assert operator_path_in("C:\\Users\\&lt;you&gt;\\x")  # decodes to a placeholder
    assert operator_path_in("C:\\Users\\Jordan%zz")


@pytest.mark.parametrize(
    "name, content",
    [
        ("latin1.txt", "caf\xe9 C:\\Users\\Jordan\\x\n".encode("latin-1")),
        ("cp1252.txt", "price \u20ac C:\\Users\\Jordan\\x\n".encode("cp1252")),
        ("gbk.txt", "\u4e2d\u6587 C:\\Users\\Jordan\\x\n".encode("gbk")),
        ("sjis.txt", "\u8868\u793a C:\\Users\\Jordan\\x\n".encode("shift-jis")),
        ("stray.md", b"C:\\Users\\Jordan\\x\n\xfa\n"),
        ("surrogate.md", b"\xed\xa0\x80 C:\\Users\\Jordan\\x\n"),
        ("utf16le.txt", "C:\\Users\\Jordan\\x\n".encode("utf-16-le")),
        ("utf16be.txt", "C:\\Users\\Jordan\\x\n".encode("utf-16-be")),
        ("utf16bom.txt", "C:\\Users\\Jordan\\x\n".encode("utf-16")),
        ("utf16lone.txt", "C:\\Users\\Jordan\\x\n".encode("utf-16") + b"\x00\xd8"),
        ("utf32le.txt", "C:\\Users\\Jordan\\x\n".encode("utf-32-le")),
        ("utf32be.txt", "C:\\Users\\Jordan\\x\n".encode("utf-32-be")),
        ("utf32bom.txt", "C:\\Users\\Jordan\\x\n".encode("utf-32")),
    ],
)
def test_text_in_any_encoding_is_scanned(tmp_path: Path, name: str, content: bytes) -> None:
    """A file is binary because of its bytes (a magic, or a NUL that is not wide text), not
    because it is not UTF-8: each of these carries a real path a reader sees."""

    packet = _scan_one_file(tmp_path, name, content)

    assert [item["path"] for item in packet["private_content_findings"]] == [name]


def test_a_binary_file_is_not_scanned_and_a_text_file_without_a_path_is_clean(
    tmp_path: Path,
) -> None:
    path_text = b"C:\\Users\\Jordan\\x\n"
    for index, content in enumerate(
        (
            b"\x00\x01" + path_text,  # a NUL byte, not wide text
            b"\x89PNG\r\n\x1a\n" + path_text,  # a known magic, no NUL
            b"%PDF-1.4\n" + path_text,
            b"PK\x03\x04" + path_text,
            b"\x7fELF" + path_text,
        )
    ):
        packet = _scan_one_file(tmp_path / str(index), "blob.dat", content)
        assert packet["private_content_findings"] == [], content
    clean = _scan_one_file(tmp_path / "clean", "x.rs", b"let a = 1;\n\xe9\n")
    assert clean["private_content_findings"] == []


_ADVERSARIAL = {
    "slashes": lambda: "/" * 1_000_000,
    "backslashes": lambda: "\\" * 1_000_000,
    "drive then backslashes": lambda: "C:" + "\\" * 1_000_000 + "Users",
    "backslashes then host": lambda: "\\" * 1_000_000 + "HOST",
    "slashes around home": lambda: "/" * 500_000 + "home" + "/" * 500_000,
    "open placeholder": lambda: "/Users/" + "<" * 1_000_000,
    "one long name": lambda: "/Users/" + "a" * 1_000_000,
    "exempt paths": lambda: "x/home/a" * 120_000,
    "placeholder paths": lambda: "/Users/Example/" * 60_000,
    "drives": lambda: "C:\\" * 250_000,
    "tildes": lambda: "~" * 1_000_000,
    "percent escapes": lambda: "%25" * 300_000,
}


@pytest.mark.parametrize("name", list(_ADVERSARIAL))
def test_the_scan_is_linear_in_a_long_run_of_separators(name: str) -> None:
    """16,000 slashes took 3.2 s and a drive with 16,000 backslashes took 8 s: a run of
    separators was tried from every position inside it."""

    case = _ADVERSARIAL[name]()
    started = time.monotonic()
    operator_path_in(case)

    assert time.monotonic() - started < 5.0


def _run_the_release_command(monkeypatch, capsys, argv: list[str], issues: list[str]):
    """Run ``interfaces/cli/repo_publication_readiness.py``'s ``main`` with the packet it would
    build replaced by a fixed one, so what is under test is the command and not the repository."""
    import json

    from interfaces.cli import repo_publication_readiness as command

    monkeypatch.setattr(
        command,
        "build_repo_publication_readiness",
        lambda root, clean_clone_status: {"clean_clone_status": clean_clone_status},
    )
    monkeypatch.setattr(command, "validate_repo_publication_readiness", lambda packet: issues)
    monkeypatch.setattr("sys.argv", ["repo_publication_readiness.py", *argv])
    try:
        command.main()
        code = 0
    except SystemExit as stop:
        code = stop.code
    return code, json.loads(capsys.readouterr().out)


def test_the_release_command_prints_the_packet_and_strict_exits_nonzero_on_an_issue(
    monkeypatch, capsys
) -> None:
    """The release command is run by the push gate through this test, not only named in a document:
    it prints the packet, adds the validation issues, and ``--strict`` turns an issue into exit 1.
    """
    code, printed = _run_the_release_command(
        monkeypatch, capsys, ["--clean-clone-status", "pass"], issues=[]
    )
    assert code == 0
    assert printed == {"clean_clone_status": "pass"}

    code, printed = _run_the_release_command(monkeypatch, capsys, ["--strict"], issues=["x"])
    assert code == 1
    assert printed["validation_issues"] == ["x"]

    code, _ = _run_the_release_command(monkeypatch, capsys, [], issues=["x"])
    assert code == 0, "without --strict an issue is reported, not an exit code"
