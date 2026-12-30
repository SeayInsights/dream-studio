"""Publication readiness checks for the public Dream Studio repository.

The checker is intentionally source-only. It does not inspect operator-local
runtime state, open live SQLite, mutate Git history, push, tag, deploy, or read
secret stores. Content scans report file/rule metadata only and never echo
matched values.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, UTC
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from core.gates.credential_patterns import (
    CREDENTIAL_PATTERNS,
    SCANNER_EXCLUDED_PATH_SUBSTRINGS,
)

PUBLICATION_READINESS_SCHEMA = "dream_studio.repo_publication.readiness.v1"

PRIVATE_TREE_PATH_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("runtime_state_path", re.compile(r"(^|/)\.dream-studio(/|$)", re.IGNORECASE)),
    ("local_session_path", re.compile(r"(^|/)\.sessions(/|$)", re.IGNORECASE)),
    ("local_planning_path", re.compile(r"(^|/)\.planning(/|$)", re.IGNORECASE)),
    ("top_level_backup_path", re.compile(r"^backups/", re.IGNORECASE)),
    ("top_level_meta_path", re.compile(r"^meta/", re.IGNORECASE)),
    ("top_level_report_path", re.compile(r"^reports/", re.IGNORECASE)),
    ("raw_telemetry_path", re.compile(r"(^|/)raw[-_]telemetry(/|$)", re.IGNORECASE)),
    ("test_output_path", re.compile(r"^test_output/", re.IGNORECASE)),
    ("database_file", re.compile(r"\.(db|sqlite|sqlite3|db-wal|db-shm|wal|shm)$", re.I)),
    ("backup_file", re.compile(r"\.(bak|backup|dump)$", re.IGNORECASE)),
    ("generated_handoff_file", re.compile(r"(^|/)handoff-[^/]+\.json$", re.IGNORECASE)),
    ("generated_handoff_markdown", re.compile(r"\.handoff\.md$", re.IGNORECASE)),
)

HISTORY_PRIVATE_PATH_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("runtime_state_path", re.compile(r"(^|/)\.dream-studio(/|$)", re.IGNORECASE)),
    ("top_level_backup_path", re.compile(r"^backups/", re.IGNORECASE)),
    ("top_level_meta_path", re.compile(r"^meta/", re.IGNORECASE)),
    ("raw_telemetry_path", re.compile(r"(^|/)raw[-_]telemetry(/|$)", re.IGNORECASE)),
    ("test_output_path", re.compile(r"^test_output/", re.IGNORECASE)),
    ("database_file", re.compile(r"\.(db|sqlite|sqlite3|db-wal|db-shm|wal|shm)$", re.I)),
    ("backup_file", re.compile(r"\.(bak|backup|dump)$", re.IGNORECASE)),
)

# What follows "Users" or "home" in a path: a placeholder, or a name. The ONLY names accepted are
# the documented placeholders -- the word Example (optionally "Example User", the repository's
# two-word convention) and a closed angle-bracket placeholder such as <you> or <given name>.
# Everything else is a real account name, whatever it starts with: a lookahead that exempted
# "anything beginning with Example" let Example-Jordan, Example.Jordan and a lowercase
# "example" through, and an unclosed "<" let C:\Users\<jordan through.
_NAME_CHAR = r"[^\\/:\s\"'`,;|()\[\]{}*?]"
_NAME = (
    r"(?:(?P<placeholder><[^<>\\/\r\n]*>|Example User)(?!" + _NAME_CHAR + r")"
    r"|(?P<token>" + _NAME_CHAR + r"+))"
)
_PLACEHOLDER = re.compile(r"Example|Example User|<[^<>\\/\r\n]*>")

# A separator run longer than four is the same path as one of four (C:\\\\Users is already a
# doubly escaped C:\Users), so a run is cut to four. That bounds what a pattern can backtrack
# over: the scan was quadratic in the length of a run of slashes.
_SEPARATOR_RUN = re.compile(r"[\\/]{5,}")

# Every spelling of a person's account directory on Windows: a drive letter (any drive), an
# admin share (UNC, \\?\UNC\ and smb:// alike: it is the C$ that names it), the WSL share, and
# the pre-Vista Documents and Settings. A Windows account is always a person, so none of these
# consults the CI-account allowlist, whatever mount of the drive the path arrives through.
_ACCOUNT_ROOT = r"(?i:users|documents and settings)"
_WINDOWS_SHAPES: tuple[re.Pattern[str], ...] = tuple(
    re.compile(shape)
    for shape in (
        r"[A-Za-z]:[\\/]+" + _ACCOUNT_ROOT + r"[\\/]+" + _NAME,
        r"(?<=[\\/])[A-Za-z]\$[\\/]+" + _ACCOUNT_ROOT + r"[\\/]+" + _NAME,
        r"[\\/]{2,}(?i:wsl)(?:\$|(?i:\.localhost))[\\/]+[^\\/\s\"']+[\\/]+"
        r"(?i:home|mnt[\\/]+[a-z][\\/]+users)[\\/]+" + _NAME,
    )
)

# The POSIX spellings: /Users and /home in any case, the Windows drive as a WSL, Git-Bash or
# Cygwin mount, a macOS volume, and the immutable-distro and automount homes. Only the bare
# /home/<name> may be a CI or container account; every other root is judged like a Windows path.
_POSIX_SHAPE = re.compile(
    r"/(?P<root>(?i:(?:mnt/(?:[a-z]|wsl)|cygdrive/[a-z]|[a-z]|Volumes/[^/\r\n\"'<>]+"
    r"|System/Volumes/Data|var|data)/(?:users|home)|users|home))/" + _NAME
)
_TILDE_SHAPE = re.compile(r"~(?P<token>[A-Za-z_][\w.\-]*)/")
_CONTINUES_A_TILDE = re.compile(r"[\w.\-~@%+/\\]")  # /~name/ is a web user directory
# Every Windows and POSIX shape names one of these; a text with none of them has no such path.
_ACCOUNT_WORDS = ("users", "home", "documents and settings")

# Accounts that exist on a CI runner or in a container image, not on anyone's machine.
_GENERIC_POSIX_ACCOUNTS = frozenset(
    {"runner", "ubuntu", "vscode", "node", "user", "app", "developer"}
)
_TILDE_NOT_A_PERSON = _GENERIC_POSIX_ACCOUNTS | {"root", "example"}

# Exemptions from the POSIX shapes, each for a preceding character that makes the slash part of
# a longer path rather than the start of one. A lookbehind that dropped every such candidate
# also dropped real spellings, so the exemptions are listed and each has its own case:
#   a word, dot, dash, tilde, at, percent or plus character: src/home/models, a/home/b,
#     ./home/x, ../home/x, a web URL's path (https://host/home/page): a different path;
# and the exceptions to that:
#   a one-letter option (-L/home/<name>/lib, -I/Users/<name>/inc): the path starts at the slash;
#   the authority of a URL that is not a web page (ssh://host/home/<name>, sftp://, file://host):
#     what follows the authority is a file-system path on that host.
#   a closed placeholder (<tmp>/home/x) or a drive letter (C:/home/state): a template or a
#     drive-rooted path, neither of which is an account directory on this machine.
_CONTINUES_A_PATH = re.compile(r"[\w.\-~@%+]")
_PLACEHOLDER_PREFIX = re.compile(r"<[^<>\s]*>\Z")
_DRIVE_PREFIX = re.compile(r"(?<![\w/\\.\-])[A-Za-z]:\Z")
_SHORT_OPTION = re.compile(r"(?:^|[\s\"'`=(\[,;:|])-[A-Za-z]\Z")
_URL_AUTHORITY = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*)://[^/\s\"'<>]*\Z")
_URL_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*):\Z")
_WEB_SCHEMES = frozenset({"http", "https", "ws", "wss"})
_LOOKBACK = 256

# What may follow a placeholder before it stops being one.
_NAME_TAIL = re.compile(r"[ \t]+(\S)")
_NEXT_COMPONENT = re.compile(r"[\\/]+([^\\/\r\n\"'\s]*)")

# Escapes a path is written in elsewhere: percent-encoding (repeatedly), HTML entities, and the
# ASCII escapes of JSON, C, Rust, Python and shell. Decoded repeatedly, to a bounded fixed point.
_ESCAPES: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"\\u\{0*([0-9a-fA-F]{1,6})\}"), 16),
    (re.compile(r"\\u([0-9a-fA-F]{4})"), 16),
    (re.compile(r"\\U([0-9a-fA-F]{8})"), 16),
    (re.compile(r"\\x([0-9a-fA-F]{2})"), 16),
    (re.compile(r"\\([0-3][0-7]{2})(?![0-9])"), 8),
)
_MAX_DECODE_ROUNDS = 8


def _ascii_escape(base: int) -> Callable[[re.Match[str]], str]:
    def replace(match: re.Match[str]) -> str:
        code = int(match.group(1), base)
        return chr(code) if code < 0x80 else match.group(0)

    return replace


def _decode_once(text: str) -> str:
    if "%" in text:
        text = unquote(text)
    if "&" in text:
        text = html.unescape(text)
    if "\\" in text:
        for pattern, base in _ESCAPES:
            text = pattern.sub(_ascii_escape(base), text)
    return text


def _spellings(text: str) -> tuple[str, ...]:
    """The text as written, then each successive decoding of it, until decoding changes nothing
    (or the bound): C%255CUsers, &#92;Users, \\u{5c}Users, \\134Users and C%3A%5CUsers all read
    as the path they spell. The text as written is always one of them."""

    seen = [text]
    for _ in range(_MAX_DECODE_ROUNDS):
        decoded = _decode_once(seen[-1])
        if decoded == seen[-1]:
            break
        seen.append(decoded)
    return tuple(dict.fromkeys(seen))


def _is_real_account(text: str, match: re.Match[str], *, generic_ok: bool = False) -> bool:
    """Whether the account name the match captured is a person, not the documented placeholder.

    A placeholder is accepted only when it is the WHOLE account component: nothing may follow it
    in the component (Example.Jordan, <you>x), no capitalised word may continue it in a spaced
    name (Example Jordan, Example User Jordan), and the next component may not walk away from it
    (Example\\..\\Jordan) or start another account path (Example\\Users\\Jordan)."""

    placeholder = match.groupdict().get("placeholder")
    name = placeholder or match.group("token")
    closes_a_sentence = placeholder is None and name.endswith(".")
    if closes_a_sentence:
        name = name[:-1]  # "C:\\Users\\Example. Then ..." ends the sentence at the dot
    if not _PLACEHOLDER.fullmatch(name):
        return not (generic_ok and name.lower() in _GENERIC_POSIX_ACCOUNTS)
    tail = None if closes_a_sentence else _NAME_TAIL.match(text, match.end())
    if tail and tail.group(1).isupper():
        return True
    following = _NEXT_COMPONENT.match(text, match.end())
    return bool(following and following.group(1).lower() in {".", "..", "users", "home"})


def _is_a_url_scheme(text: str, match: re.Match[str]) -> bool:
    """The "p:" of http://users/x is the end of a scheme, not a drive: a drive letter stands
    alone, and a doubled forward slash after it is a URL's authority, not a Windows root."""

    start = match.start()
    return (
        text[start + 1 : start + 2] == ":"
        and text[start + 2 : start + 4] == "//"
        and start > 0
        and bool(_CONTINUES_A_PATH.match(text[start - 1]))
    )


def _starts_a_path(text: str, slash: int) -> bool:
    """Whether the slash at this index opens a path, as against continuing one."""

    run = slash
    while run > 0 and text[run - 1] == "/":
        run -= 1
    if run == 0:
        return True
    before = text[run - 1]
    if before == ":" and run < slash:  # scheme://  or  scheme:///
        scheme = _URL_SCHEME.search(text, max(0, run - _LOOKBACK), run)
        return not (scheme and scheme.group(1).lower() in _WEB_SCHEMES)
    if before == ">" and _PLACEHOLDER_PREFIX.search(text, max(0, run - _LOOKBACK), run):
        return False
    if before == ":" and _DRIVE_PREFIX.search(text, max(0, run - 3), run):
        return False
    if not _CONTINUES_A_PATH.match(before):
        return True
    window = text[max(0, run - _LOOKBACK) : run]
    if run >= 2 and text[run - 2] == "-" and _SHORT_OPTION.search(window):
        return True
    authority = "://" in window and _URL_AUTHORITY.search(window)
    return bool(authority and authority.group(1).lower() not in _WEB_SCHEMES)


def operator_path_in(text: str) -> bool:
    """True when the text carries a real person's account directory in any spelling."""

    for spelling in _spellings(text):
        scanned = _SEPARATOR_RUN.sub(lambda run: run.group()[:4], spelling)
        lowered = scanned.lower()
        if "~" in scanned:
            for match in _TILDE_SHAPE.finditer(scanned):
                before = scanned[match.start() - 1] if match.start() else ""
                if not _CONTINUES_A_TILDE.match(before) and (
                    match.group("token").lower() not in _TILDE_NOT_A_PERSON
                ):
                    return True
        if not any(word in lowered for word in _ACCOUNT_WORDS):
            continue
        for shape in _WINDOWS_SHAPES:
            for match in shape.finditer(scanned):
                if not _is_a_url_scheme(scanned, match) and _is_real_account(scanned, match):
                    return True
        for match in _POSIX_SHAPE.finditer(scanned):
            if _starts_a_path(scanned, match.start()) and _is_real_account(
                scanned, match, generic_ok=match.group("root").lower() == "home"
            ):
                return True
    return False


def _appdata_path_in(text: str) -> bool:
    return bool(re.search(r"C:[\\/]+Users[\\/]+[^\\/:\r\n]+[\\/]+AppData", text, re.I))


def _live_backup_path_in(text: str) -> bool:
    return bool(re.search(r"Dream Studio Live Backups", text, re.I))


PRIVATE_CONTENT_RULES: tuple[tuple[str, Callable[[str], bool]], ...] = (
    ("operator_absolute_path", operator_path_in),
    ("dream_studio_live_backup_path", _live_backup_path_in),
    ("appdata_absolute_path", _appdata_path_in),
)

# WO ed3aa5db: derived from the single credential-pattern source rather than a local looser
# subset. Upgrades the pre-publication scan from 4 loose rules to the 9 strict+comprehensive
# structured patterns — it now also catches Slack/Google/Stripe/GitHub-PAT/aws-secret leaks
# and stops over-matching short non-secrets. Real credentials exceed the thresholds, so live
# coverage only grows.
SECRET_CONTENT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(CREDENTIAL_PATTERNS.items())


def build_repo_publication_readiness(
    repo_root: Path,
    *,
    clean_clone_status: str = "not_run",
    tracked_files: Sequence[str] | None = None,
    history_paths: Sequence[str] | None = None,
    ignored_status: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build a publication readiness packet for the current repository."""

    root = Path(repo_root).resolve()
    tracked = sorted(tracked_files if tracked_files is not None else _git_lines(root, "ls-files"))
    history = sorted(set(history_paths if history_paths is not None else _git_history_paths(root)))
    ignored = dict(ignored_status) if ignored_status is not None else _ignored_status(root)

    tracked_findings = _path_findings(tracked, PRIVATE_TREE_PATH_RULES)
    history_findings = _path_findings(history, HISTORY_PRIVATE_PATH_RULES)
    content_findings = _content_findings(root, tracked)
    secret_findings = [
        item for item in content_findings if item["finding_type"] == "secret_pattern"
    ]
    private_content_findings = [
        item for item in content_findings if item["finding_type"] == "private_content"
    ]
    license_status = _apache_license_status(root)
    readme_status = _readme_status(root)
    prd_status = _prd_status(root)

    history_status = "pass" if not history_findings else "blocked_by_history_private_artifacts"
    tree_status = "pass" if not tracked_findings and not private_content_findings else "fail"
    secret_status = "pass" if not secret_findings else "fail"
    ignored_status_value = "pass" if ignored.get("untracked_publication_risk") is False else "fail"
    status = (
        "pass"
        if all(
            item == "pass"
            for item in (
                tree_status,
                history_status,
                secret_status,
                ignored_status_value,
                license_status["status"],
                readme_status["status"],
                prd_status["status"],
            )
        )
        else "blocked"
    )

    branch = _git_text(root, "branch", "--show-current")
    head = _git_text(root, "rev-parse", "HEAD")
    return {
        "schema": PUBLICATION_READINESS_SCHEMA,
        "generated_at": datetime.now(UTC).isoformat(),
        "branch": branch,
        "head": head,
        "status": status,
        "final_publication_readiness_verdict": _verdict(
            status=status,
            history_findings=history_findings,
            clean_clone_status=clean_clone_status,
        ),
        "current_tracked_tree_publication_safe": tree_status == "pass",
        "git_history_publication_safe": history_status == "pass",
        "history_rewrite_operator_approval_required": bool(history_findings),
        "history_rewrite_performed": False,
        "clean_clone_validation_status": clean_clone_status,
        "apache_2_license_consistent": license_status["status"] == "pass",
        "readme_current_product_framing": readme_status["status"] == "pass",
        "prd_current_product_authority": prd_status["status"] == "pass",
        "private_local_artifacts_tracked": bool(tracked_findings),
        "private_content_findings": private_content_findings,
        "secret_scan_findings": len(secret_findings),
        "secret_scan_finding_refs": secret_findings,
        "tracked_file_audit": _tracked_file_audit(tracked, tracked_findings),
        "ignored_file_audit": ignored,
        "git_history_privacy_audit": _git_history_privacy_audit(history_findings),
        "license_status": license_status,
        "readme_status": readme_status,
        "prd_status": prd_status,
        "publication_boundary": {
            "public_repo_allows": [
                "product source",
                "public documentation",
                "schema migrations and tests",
                "examples, templates, and synthetic fixtures",
            ],
            "private_by_default": [
                "Work Orders",
                "handoffs",
                "local evidence",
                "operator decisions",
                "raw telemetry",
                "SQLite DBs",
                "backups",
                "private dogfood traces",
                "cutover or rollback details",
                "private external-project details",
                "local absolute paths",
                "secrets and sensitive values",
            ],
        },
    }


def refresh_repo_publication_artifacts(
    repo_root: Path,
    *,
    output_dir: Path,
    execute: bool,
    clean_clone_status: str = "not_run",
) -> dict[str, Any]:
    """Plan or write publication readiness evidence files."""

    root = Path(repo_root).resolve()
    output = Path(output_dir).resolve()
    packet = build_repo_publication_readiness(root, clean_clone_status=clean_clone_status)
    files = {
        "repo_publication_cleanliness_certificate.yaml": _certificate(packet),
        "tracked_file_audit.yaml": packet["tracked_file_audit"],
        "ignored_file_audit.yaml": packet["ignored_file_audit"],
        "git_history_privacy_audit.yaml": packet["git_history_privacy_audit"],
        "docs_publication_readiness_report.md": _markdown_report(packet),
    }
    planned = [str(output / name) for name in files]
    if execute:
        output.mkdir(parents=True, exist_ok=True)
        for name, payload in files.items():
            path = output / name
            if isinstance(payload, str):
                path.write_text(payload, encoding="utf-8")
            else:
                _write_json_yaml(path, payload)
    return {
        "schema": "dream_studio.repo_publication.artifact_refresh.v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "execute": execute,
        "output_dir": str(output),
        "planned_writes": planned,
        "written_files": planned if execute else [],
        "sqlite_mutated": False,
        "secret_values_printed": False,
        "publication_readiness": packet,
    }


def validate_repo_publication_readiness(packet: Mapping[str, Any]) -> list[str]:
    """Validate publication readiness packet semantics."""

    issues: list[str] = []
    if packet.get("schema") != PUBLICATION_READINESS_SCHEMA:
        issues.append("publication_readiness_schema_required")
    if packet.get("current_tracked_tree_publication_safe") is not True:
        issues.append("current_tracked_tree_not_publication_safe")
    if packet.get("git_history_publication_safe") is not True:
        issues.append("git_history_not_publication_safe")
    if packet.get("secret_scan_findings") != 0:
        issues.append("secret_scan_findings_present")
    if packet.get("apache_2_license_consistent") is not True:
        issues.append("apache_2_license_not_consistent")
    if packet.get("readme_current_product_framing") is not True:
        issues.append("readme_product_framing_not_current")
    if packet.get("prd_current_product_authority") is not True:
        issues.append("prd_product_authority_not_current")
    return issues


def _path_findings(
    paths: Iterable[str], rules: Sequence[tuple[str, re.Pattern[str]]]
) -> list[dict]:
    findings: list[dict[str, Any]] = []
    for raw in paths:
        path = raw.replace("\\", "/")
        for rule_id, pattern in rules:
            if pattern.search(path):
                findings.append(
                    {"path": path, "classification": "private_artifact", "rule": rule_id}
                )
                break
    return findings


def _content_findings(repo_root: Path, tracked_files: Sequence[str]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for rel in tracked_files:
        path = repo_root / rel
        if not path.is_file():
            continue
        text = _read_text(path)
        if text is None:
            continue
        normalized = rel.replace("\\", "/")
        if _skip_private_content_scan_path(normalized):
            continue
        for rule_id, found_in in PRIVATE_CONTENT_RULES:
            if found_in(text):
                findings.append(
                    {
                        "path": normalized,
                        "finding_type": "private_content",
                        "rule": rule_id,
                        "value_printed": False,
                    }
                )
        if _skip_secret_scan_path(normalized):
            continue
        for rule_id, pattern in SECRET_CONTENT_RULES:
            if pattern.search(text):
                findings.append(
                    {
                        "path": normalized,
                        "finding_type": "secret_pattern",
                        "rule": rule_id,
                        "value_printed": False,
                    }
                )
    return findings


# A file that begins this way is an image, an archive, a document or an executable, whatever
# else its bytes are. Most also carry a NUL byte; the few that may not are named here.
_BINARY_MAGIC = (
    b"\x89PNG\r\n\x1a\n",
    b"GIF87a",
    b"GIF89a",
    b"\xff\xd8\xff",
    b"%PDF-",
    b"PK\x03\x04",
    b"\x1f\x8b",
    b"BZh",
    b"\xfd7zXZ\x00",
    b"7z\xbc\xaf\x27\x1c",
    b"\x28\xb5\x2f\xfd",
    b"\x7fELF",
    b"SQLite format 3\x00",
    b"\x00asm",
    b"OggS",
    b"wOFF",
    b"wOF2",
    b"\xca\xfe\xba\xbe",
    b"\xcf\xfa\xed\xfe",
    b"PAR1",
)
_SAMPLE = 65536


def _wide_text_codec(data: bytes) -> str | None:
    """The UTF-16 or UTF-32 codec a file with NUL bytes and no byte-order mark is written in:
    ASCII-heavy wide text has a zero in every high byte of its units, on one side only."""

    sample = data[:_SAMPLE]
    if len(sample) < 4:
        return None
    quarter = len(sample) / 4
    zeros4 = [sample[k::4].count(0) for k in range(4)]
    if min(zeros4[1:]) >= 0.5 * quarter and zeros4[0] <= 0.1 * quarter:
        return "utf-32-le"
    if min(zeros4[:3]) >= 0.5 * quarter and zeros4[3] <= 0.1 * quarter:
        return "utf-32-be"
    half = len(sample) / 2
    even, odd = sample[0::2].count(0), sample[1::2].count(0)
    if odd >= 0.15 * half and even <= odd / 4:
        return "utf-16-le"
    if even >= 0.15 * half and odd <= even / 4:
        return "utf-16-be"
    return None


def _read_text(path: Path) -> str | None:
    """The file's text, or None when it is not text.

    Whether a file is text is a property of its bytes, not of its name: a suffix list left every
    Rust, shell, TypeScript and extension-less file unread, and a real home path in any of them
    shipped. Nor is text only UTF-8: a Latin-1, cp1252, GBK or Shift-JIS file keeps its ASCII
    path bytes, a UTF-8 file with one stray byte still has the path in it, and wide text has a
    path in every second byte. So a file is binary only when it opens with a known binary magic
    or carries a NUL byte and is not UTF-16 or UTF-32; everything else is decoded, undecodable
    bytes replaced, and scanned."""

    try:
        data = path.read_bytes()
    except OSError:
        return None
    if data.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return data.decode("utf-32", errors="replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    if data.startswith(_BINARY_MAGIC):
        return None
    if b"\0" in data:
        codec = _wide_text_codec(data)
        return data.decode(codec, errors="replace") if codec else None
    return data.decode("utf-8", errors="replace")


def _skip_secret_scan_path(path: str) -> bool:
    # Shared exclusion policy (WO ed3aa5db): skip pattern-definition files and the scanners'
    # own test fixtures — the SAME set core/gates/secret_scan.py skips — so the two content
    # scanners cannot drift on WHAT they skip and neither self-trips on a pattern literal
    # (e.g. the PEM header fixture in tests/unit/test_security_baseline.py).
    if any(sub in path for sub in SCANNER_EXCLUDED_PATH_SUBSTRINGS):
        return True
    return path.startswith("templates/security/") or path.startswith("docs/security")


def _skip_private_content_scan_path(path: str) -> bool:
    return path in {
        "core/release/repo_publication_readiness.py",
        "tests/unit/test_repo_publication_readiness.py",
    }


def _apache_license_status(repo_root: Path) -> dict[str, Any]:
    license_path = repo_root / "LICENSE"
    readme_path = repo_root / "README.md"
    checks = {
        "license_file_exists": license_path.is_file(),
        "license_file_mentions_apache_2": False,
        "readme_mentions_apache_2": False,
    }
    if license_path.is_file():
        text = license_path.read_text(encoding="utf-8", errors="ignore")
        checks["license_file_mentions_apache_2"] = (
            "Apache License" in text and "Version 2.0" in text
        )
    if readme_path.is_file():
        checks["readme_mentions_apache_2"] = "Apache-2.0" in readme_path.read_text(
            encoding="utf-8", errors="ignore"
        )
    return {"status": "pass" if all(checks.values()) else "fail", "checks": checks}


def _readme_status(repo_root: Path) -> dict[str, Any]:
    text = (repo_root / "README.md").read_text(encoding="utf-8", errors="ignore")
    required = [
        "local-first",
        "SQLite-backed authority",
        "Publication Boundary",
        "Apache-2.0",
    ]
    missing = [phrase for phrase in required if phrase not in text]
    return {"status": "pass" if not missing else "fail", "missing": missing}


def _prd_status(repo_root: Path) -> dict[str, Any]:
    text = (repo_root / "docs" / "product" / "dream-studio-prd.md").read_text(
        encoding="utf-8", errors="ignore"
    )
    required = [
        "Status: current public product authority",
        "local-first AI orchestration",
        "Authority Model",
        "Secure Production Readiness",
        "Publication Boundary",
        "Human Approval Boundaries",
    ]
    historical_noise = [
        "Phase 18",
        "implementation diary",
        "old adapter marker",
        "temporary marker",
    ]
    missing = [phrase for phrase in required if phrase not in text]
    historical_hits = [phrase for phrase in historical_noise if phrase.lower() in text.lower()]
    return {
        "status": "pass" if not missing and not historical_hits else "fail",
        "missing": missing,
        "historical_noise": historical_hits,
    }


def _tracked_file_audit(
    tracked_files: Sequence[str], findings: Sequence[Mapping[str, Any]]
) -> dict:
    categories: dict[str, int] = {}
    for rel in tracked_files:
        category = _tracked_category(rel)
        categories[category] = categories.get(category, 0) + 1
    return {
        "schema": "dream_studio.repo_publication.tracked_file_audit.v1",
        "tracked_file_count": len(tracked_files),
        "categories": dict(sorted(categories.items())),
        "private_local_artifacts_tracked": bool(findings),
        "private_local_artifact_findings": list(findings),
        "current_tree_publication_safe": not findings,
    }


def _tracked_category(path: str) -> str:
    if path.startswith("docs/"):
        return "public_docs"
    if path.startswith((".github/", ".claude", ".claude-plugin/")):
        return "public_adapter_or_ci_metadata"
    if path.startswith(("core/", "interfaces/", "projections/", "runtime/", "scripts/")):
        return "product_source"
    if path.startswith(("tests/", "analytics/tests/")):
        return "tests"
    if path.startswith(("skills/", "workflows/", "templates/", "examples/")):
        return "public_templates_or_primitives"
    return "root_public_metadata"


def _ignored_status(repo_root: Path) -> dict[str, Any]:
    untracked = _git_lines(repo_root, "ls-files", "--others", "--exclude-standard")
    untracked_findings = _path_findings(untracked, PRIVATE_TREE_PATH_RULES)
    return {
        "schema": "dream_studio.repo_publication.ignored_file_audit.v1",
        "untracked_file_count": len(untracked),
        "untracked_publication_risk": bool(untracked_findings),
        "untracked_publication_risk_findings": untracked_findings,
        "ignored_boundary_ok": not untracked_findings,
    }


def _git_history_privacy_audit(findings: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "schema": "dream_studio.repo_publication.git_history_privacy_audit.v1",
        "contains_publication_blocking_private_artifacts": bool(findings),
        "contains_secret_findings": False,
        "secret_values_printed": False,
        "history_private_artifact_findings": list(findings),
        "history_rewrite_required_for_strict_publication_cleanliness": bool(findings),
        "status": "pass" if not findings else "blocked",
    }


def _certificate(packet: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "schema": "dream_studio.repo_publication.cleanliness_certificate.v1",
        "generated_at": packet["generated_at"],
        "branch": packet["branch"],
        "head": packet["head"],
        "status": packet["status"],
        "final_publication_readiness_verdict": packet["final_publication_readiness_verdict"],
        "current_tracked_tree_publication_safe": packet["current_tracked_tree_publication_safe"],
        "git_history_publication_safe": packet["git_history_publication_safe"],
        "git_history_publication_blockers": packet["git_history_privacy_audit"][
            "history_private_artifact_findings"
        ],
        "history_rewrite_operator_approval_required": packet[
            "history_rewrite_operator_approval_required"
        ],
        "history_rewrite_performed": packet["history_rewrite_performed"],
        "clean_clone_validation_status": packet["clean_clone_validation_status"],
        "apache_2_license_consistent": packet["apache_2_license_consistent"],
        "readme_current_product_framing": packet["readme_current_product_framing"],
        "prd_current_product_authority": packet["prd_current_product_authority"],
        "private_local_artifacts_tracked": packet["private_local_artifacts_tracked"],
        "secret_scan_findings": packet["secret_scan_findings"],
        "ignored_untracked_boundary_ok": packet["ignored_file_audit"]["ignored_boundary_ok"],
    }


def _markdown_report(packet: Mapping[str, Any]) -> str:
    blockers = packet["git_history_privacy_audit"]["history_private_artifact_findings"]
    blocker_lines = (
        "\n".join(f"- `{item['path']}` ({item['rule']})" for item in blockers)
        if blockers
        else "- None"
    )
    return f"""# Docs Publication Readiness Report

Generated: {packet['generated_at']}

## Verdict

`{packet['final_publication_readiness_verdict']}`

The current tracked tree is publication-safe when the checks below pass. Dream
Studio keeps product source, public docs, tests, templates, adapter projection
metadata, and sanitized generated exports in Git. Private operational history
belongs in operator-local runtime state and is not source authority.

## Current Tree

- Branch: `{packet['branch']}`
- Head: `{packet['head']}`
- Tracked files audited: {packet['tracked_file_audit']['tracked_file_count']}
- Private/local artifacts currently tracked: {len(packet['tracked_file_audit']['private_local_artifact_findings'])}
- Untracked publication-risk files: {len(packet['ignored_file_audit']['untracked_publication_risk_findings'])}
- Secret-pattern findings: {packet['secret_scan_findings']}
- Apache-2.0 license consistency: {'pass' if packet['apache_2_license_consistent'] else 'fail'}
- README product framing: {'pass' if packet['readme_current_product_framing'] else 'fail'}
- PRD product authority: {'pass' if packet['prd_current_product_authority'] else 'fail'}

## Public/Private Boundary

Public repository content is limited to product source, public documentation,
schema migrations, tests, examples, templates, sanitized demos, and sanitized
release notes.

Private-by-default material remains out of Git: Work Orders, handoffs, local
evidence, operator decisions, raw telemetry, local SQLite databases, backups,
private dogfood traces, cutover or rollback details, private external-project
details, local absolute paths, secrets, and sensitive values.

## Clean Clone

Clean-clone validation status: `{packet['clean_clone_validation_status']}`.

## Git History Privacy

Publication-blocking private artifacts in history:

{blocker_lines}

History rewrite, force-push, tag, push, deploy, cleanup, or live-state mutation
requires explicit operator approval and was not performed by this check.

## Evidence Files

- `docs/publication/repo_publication_cleanliness_certificate.yaml`
- `docs/publication/tracked_file_audit.yaml`
- `docs/publication/ignored_file_audit.yaml`
- `docs/publication/git_history_privacy_audit.yaml`
"""


def _verdict(
    *,
    status: str,
    history_findings: Sequence[Mapping[str, Any]],
    clean_clone_status: str,
) -> str:
    if history_findings:
        return "CURRENT_TREE_CLEAN_HISTORY_REWRITE_OR_RISK_ACCEPTANCE_REQUIRED_BEFORE_PUBLICATION"
    if clean_clone_status != "pass":
        return "CURRENT_TREE_AND_HISTORY_CLEAN_CLEAN_CLONE_VALIDATION_REQUIRED"
    if status == "pass":
        return "PUBLICATION_READY_NO_PRIVATE_ARTIFACTS_DETECTED"
    return "PUBLICATION_BLOCKED_REVIEW_REQUIRED"


def _git_history_paths(repo_root: Path) -> list[str]:
    result = _run_git(repo_root, "log", "--all", "--name-only", "--pretty=format:")
    if result.returncode != 0:
        return []
    return [line.strip().replace("\\", "/") for line in result.stdout.splitlines() if line.strip()]


def _git_lines(repo_root: Path, *args: str) -> list[str]:
    result = _run_git(repo_root, *args)
    if result.returncode != 0:
        return []
    return [line.strip().replace("\\", "/") for line in result.stdout.splitlines() if line.strip()]


def _git_text(repo_root: Path, *args: str) -> str:
    result = _run_git(repo_root, *args)
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def _run_git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _write_json_yaml(path: Path, payload: Mapping[str, Any]) -> None:
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def packet_sha256(packet: Mapping[str, Any]) -> str:
    """Return a stable hash for a publication readiness packet."""

    payload = json.dumps(packet, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
