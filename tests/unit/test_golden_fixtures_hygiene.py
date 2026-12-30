r"""No recorded golden fixture holds a Windows extended-length or device-namespace path.

`ds_golden::repo_root()` used to answer `\\?\C:\...` on Windows because it canonicalised, and
anything a test recorded from a path under it carried that prefix into the committed fixture:
a golden recorded on Windows then differed from one recorded on Linux or macOS. The root is a
plain path now (`repo_root_has_no_extended_length_prefix` in
`rust/ds-doors/tests/reference_harness.rs`); this is the other half, a check over what is
actually recorded, so a fixture recorded through some other path cannot bring the prefix back.

A fixture is JSON, so the prefix appears raw (`\\?\C:`), escaped (`\\\\?\\C:`), spelled with JSON
unicode escapes (`\u005c\u005c?\u005c`) or as the device-namespace form (`\\.\C:\`) in any of
those spellings. The scan covers every directory the recorder (`ds_golden::golden`) writes to,
on disk as well as in git, so a fixture just recorded and not yet added is checked too.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# A file below any `tests/golden*` directory (`tests/golden`, `tests/golden_inputs`, ...).
_GOLDEN_PATH = re.compile(r"(?:^|/)tests/golden[^/]*/")
# `\\?\` as written in a source or raw string, `\\\\?\\` as JSON escapes it, `//?/` as Windows
# also accepts it; and the device namespace `\\.\` in the same spellings. Windows does not fold
# case in a device name, so the whole pattern is case-insensitive (`\\.\unc\`, `\\.\c:\`).
# After `\\.\` a drive is a letter and `:` followed by a separator (`\\.\C:\`; a bare `\\.\d:` is
# a JSON-escaped regex), and any other device name is two or more word characters (`UNC`,
# `Volume{..}`, `GLOBALROOT`, `PhysicalDrive0`, `pipe`, `COM1`, `NUL`). One character after `\\.\`
# is a regex class (`\.\d+`, `\.\w`, `\.\s*`), not a device. The cost: a JSON-escaped regex such as
# `\.\dd` or `\.\d:\` is read as a device and fails the scan, which is the safe direction.
# Scanned after `_decode_unicode_escapes`, so `\u005c\u005c?\u005c` is the same thing.
_SEP = r"(?:\\{1,2}|/)"
_EXTENDED_LENGTH = re.compile(
    r"(?:\\{2,4}|//)(?:\?|\.(?=" + _SEP + r"(?:[a-z]:" + _SEP + r"|[a-z0-9$]{2,})))" + _SEP,
    re.IGNORECASE,
)
# The recorder directories the scan must cover are a derived list; fewer than this means the
# search stopped seeing callers (there are 12 today).
MINIMUM_RECORDER_DIRECTORIES = 10
_UNICODE_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")
# The recorder (`fixture_path` in rust/ds-golden/src/lib.rs) writes `<crate dir>/tests/golden/`.
_RECORDER_LAYOUT = re.compile(r'\.join\("tests"\)\s*\.join\("golden"\)')
# A call of the recorder; the first argument is the crate directory it writes below.
_RECORDER_CALL = re.compile(r'(?<!fn )\bgolden\(\s*(env!\("CARGO_MANIFEST_DIR"\)|[^,\s)]*)')


def _decode_unicode_escapes(raw: bytes) -> str:
    """The text of ``raw`` with JSON `\\uXXXX` escapes turned into the characters they spell."""
    text = raw.decode("utf-8", errors="replace")
    return _UNICODE_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text)


def golden_fixture_files(repo: Path = REPO_ROOT) -> list[str]:
    """Every file under a `tests/golden*` directory, tracked or not yet added, as posix paths."""
    listed = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        check=True,
        capture_output=True,
    ).stdout.decode("utf-8")
    return sorted({p for p in listed.split("\0") if p and _GOLDEN_PATH.search(p)})


def recorder_output_directories(repo: Path = REPO_ROOT) -> list[str]:
    """The directory of each crate that calls the recorder, as `rust/<crate>/tests/golden`.

    Read from the source: the recorder writes below the directory its first argument names, and
    every caller passes `env!("CARGO_MANIFEST_DIR")`. A call that names its directory any other
    way writes somewhere this check cannot predict, so it is an error and not a skipped call.
    """
    layout = (repo / "rust/ds-golden/src/lib.rs").read_text(encoding="utf-8")
    assert _RECORDER_LAYOUT.search(layout), (
        "ds_golden::fixture_path no longer writes `<crate dir>/tests/golden/<name>.json`: "
        "update recorder_output_directories to the new layout"
    )
    found: set[str] = set()
    for source in sorted((repo / "rust").glob("*/**/*.rs")):
        rel = source.relative_to(repo).as_posix()
        crate = rel.split("/")[1]
        if crate in {"ds-golden", "target"}:
            continue
        for first in _RECORDER_CALL.findall(source.read_text(encoding="utf-8")):
            assert first == 'env!("CARGO_MANIFEST_DIR")', (
                f"{rel} calls the golden recorder with `{first}`: its output directory is not "
                "rust/<crate>/tests/golden, so the hygiene scan may not cover it"
            )
            found.add(f"rust/{crate}/tests/golden")
    return sorted(found)


def assert_scan_covers_recorder_directories(directories: list[str], scanned: list[str]) -> None:
    """Fail unless enough recorder directories were found and the scan sees a file in each."""
    assert (
        len(directories) >= MINIMUM_RECORDER_DIRECTORIES
    ), f"found only {directories}: the search no longer sees callers"
    for directory in directories:
        assert any(
            p.startswith(directory + "/") for p in scanned
        ), f"the recorder writes to {directory}/ but the hygiene scan sees no file there"


def files_with_extended_length_path(root: Path, relative_paths: list[str]) -> list[str]:
    """The files among ``relative_paths`` (under ``root``) that contain the prefix."""
    return [
        rel
        for rel in relative_paths
        if _EXTENDED_LENGTH.search(_decode_unicode_escapes((root / rel).read_bytes()))
    ]


def test_no_golden_contains_an_extended_length_path():
    golden = golden_fixture_files()
    assert golden, "found no golden fixture: the search no longer sees them"
    offenders = files_with_extended_length_path(REPO_ROOT, golden)
    assert not offenders, (
        "a recorded golden holds a Windows extended-length or device path (\\\\?\\ or \\\\.\\); fix the "
        "generation so it records a plain path and re-record with "
        "rust/tools/regen-golden.sh, do not hand-edit: " + ", ".join(offenders)
    )


def test_the_check_sees_the_prefix_raw_and_json_escaped(tmp_path):
    raw = tmp_path / "raw.json"
    raw.write_bytes(rb'{"output": "\\?\C:\repo"}')
    escaped = tmp_path / "escaped.json"
    escaped.write_text('{"output": "\\\\\\\\?\\\\C:\\\\repo"}', encoding="utf-8")
    forward = tmp_path / "forward.json"
    forward.write_text('{"output": "//?/C:/repo"}', encoding="utf-8")
    plain = tmp_path / "plain.json"
    plain.write_text('{"output": "C:\\\\repo", "q": "a?b"}', encoding="utf-8")
    names = ["raw.json", "escaped.json", "forward.json", "plain.json"]
    assert files_with_extended_length_path(tmp_path, names) == [
        "raw.json",
        "escaped.json",
        "forward.json",
    ]


def test_a_copy_of_a_real_golden_with_the_prefix_reintroduced_is_caught(tmp_path):
    source = REPO_ROOT / golden_fixture_files()[0]
    copy = tmp_path / "tests" / "golden" / source.name
    copy.parent.mkdir(parents=True)
    # Serialised the way the recorder writes it: a root path inside a JSON string.
    copy.write_text(
        source.read_text(encoding="utf-8").rstrip()[:-1] + ', "leak": "\\\\\\\\?\\\\C:\\\\repo"}\n',
        encoding="utf-8",
    )
    rel = copy.relative_to(tmp_path).as_posix()
    assert _GOLDEN_PATH.search(rel)
    assert files_with_extended_length_path(tmp_path, [rel]) == [rel]


def test_the_detector_catches_device_namespace_and_unicode_escaped_prefixes(tmp_path):
    planted = {
        "device_raw.json": rb'{"output": "\\.\C:\repo"}',
        "device_escaped.json": rb'{"output": "\\\\.\\C:\\repo"}',
        "device_forward.json": b'{"output": "//./C:/repo"}',
        "device_unicode.json": rb'{"output": "\u005c\u005c.\u005cC:\u005crepo"}',
        "device_unicode_all.json": rb'{"output": "\u005C\u005C\u002e\u005C\u0043\u003a\u005Crepo"}',
        "extended_unicode.json": rb'{"output": "\u005c\u005c?\u005cC:\u005crepo"}',
        "extended_unicode_upper.json": rb'{"output": "\u005C\u005C\u003f\u005CC:"}',
        "mixed.json": rb'{"output": "\\\u005c?\u005cC:"}',
    }
    for name, content in planted.items():
        (tmp_path / name).write_bytes(content)
    clean = {
        "regex.json": rb'{"pattern": "a\\.\\d+", "q": "a?b", "u": "caf\u00e9"}',
        "plain_unicode.json": rb'{"output": "C:\u005crepo", "dot": "x\u002ey"}',
    }
    for name, content in clean.items():
        (tmp_path / name).write_bytes(content)
    assert files_with_extended_length_path(tmp_path, [*planted, *clean]) == list(planted)


def test_the_scan_covers_every_recorder_output_directory():
    assert_scan_covers_recorder_directories(recorder_output_directories(), golden_fixture_files())


def test_the_scan_sees_a_fixture_that_is_recorded_but_not_yet_added(tmp_path):
    repo = tmp_path
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    fixture = repo / "rust" / "ds-x" / "tests" / "golden" / "fresh.json"
    fixture.parent.mkdir(parents=True)
    fixture.write_text('{"output": "\\\\?\\C:\\repo"}', encoding="utf-8")
    assert golden_fixture_files(repo) == ["rust/ds-x/tests/golden/fresh.json"]
    assert files_with_extended_length_path(repo, golden_fixture_files(repo)) == [
        "rust/ds-x/tests/golden/fresh.json"
    ]


def test_a_recorder_call_naming_its_directory_another_way_is_refused(tmp_path):
    (tmp_path / "rust" / "ds-golden" / "src").mkdir(parents=True)
    (tmp_path / "rust" / "ds-golden" / "src" / "lib.rs").write_text(
        'Path::new(crate_dir)\n.join("tests")\n.join("golden")\n', encoding="utf-8"
    )
    caller = tmp_path / "rust" / "ds-x" / "tests" / "p.rs"
    caller.parent.mkdir(parents=True)
    caller.write_text('let w = golden(env!("CARGO_MANIFEST_DIR"), "a", &i, f);\n', encoding="utf-8")
    assert recorder_output_directories(tmp_path) == ["rust/ds-x/tests/golden"]
    caller.write_text('let w = golden(\n    some_dir, "a", &i, f);\n', encoding="utf-8")
    try:
        recorder_output_directories(tmp_path)
    except AssertionError as refused:
        assert "some_dir" in str(refused)
    else:
        raise AssertionError("a recorder call with an unnamed directory was accepted")


def _scan(tmp_path, planted: dict[str, bytes]) -> list[str]:
    for name, content in planted.items():
        (tmp_path / name).write_bytes(content)
    return files_with_extended_length_path(tmp_path, list(planted))


def test_every_device_namespace_branch_is_pinned_and_case_insensitive(tmp_path):
    # One planted spelling per device-namespace branch, each in the raw, JSON-escaped and
    # forward-slash forms and in the case a Windows caller may use: a drive letter in either case,
    # `UNC`, `Volume{`, `GLOBALROOT`. Dropping a branch, restricting the letter to upper case or
    # matching a name case-sensitively leaves one of these unflagged.
    planted = {
        "drive_upper.json": rb'{"p": "\\.\C:\repo"}',
        "drive_lower.json": rb'{"p": "\\.\c:\repo"}',
        "drive_lower_escaped.json": rb'{"p": "\\\\.\\c:\\repo"}',
        "drive_lower_forward.json": b'{"p": "//./c:/repo"}',
        "unc_upper.json": rb'{"p": "\\.\UNC\server\share"}',
        "unc_lower.json": rb'{"p": "\\.\unc\server\share"}',
        "unc_mixed_escaped.json": rb'{"p": "\\\\.\\Unc\\server"}',
        "unc_lower_forward.json": b'{"p": "//./unc/server/share"}',
        "volume_upper.json": rb'{"p": "\\.\Volume{01234567}\x"}',
        "volume_lower.json": rb'{"p": "\\.\volume{01234567}\x"}',
        "volume_lower_escaped.json": rb'{"p": "\\\\.\\volume{01234567}\\x"}',
        "globalroot_upper.json": rb'{"p": "\\.\GLOBALROOT\Device\X"}',
        "globalroot_lower.json": rb'{"p": "\\.\globalroot\Device\X"}',
        "globalroot_lower_escaped.json": rb'{"p": "\\\\.\\globalroot\\Device"}',
    }
    assert _scan(tmp_path, planted) == list(planted)


def test_the_drive_form_needs_a_separator_and_any_other_device_name_is_caught(tmp_path):
    # Decision (d): a drive is a letter and `:` followed by a separator, so a JSON-escaped regex
    # `\.\d:` (written `\\.\\d:`) is not a drive. Decision (e): any name of two or more word
    # characters after `\\.\` is a device (PhysicalDrive0, pipe, COM1, NUL); one character is a
    # regex class and is left alone. The cost is documented beside `_EXTENDED_LENGTH`.
    devices = {
        "physical.json": rb'{"p": "\\.\PhysicalDrive0"}',
        "pipe.json": rb'{"p": "\\.\pipe\x"}',
        "pipe_escaped.json": rb'{"p": "\\\\.\\pipe\\x"}',
        "com.json": rb'{"p": "\\.\COM1"}',
        "nul.json": rb'{"p": "\\.\NUL"}',
        "nul_forward.json": b'{"p": "//./nul"}',
    }
    regexes = {
        "digit_colon.json": rb'{"pattern": "a\\.\\d:"}',
        "digit_plus.json": rb'{"pattern": "a\\.\\d+"}',
        "word.json": rb'{"pattern": "a\\.\\w"}',
        "space_star.json": rb'{"pattern": "a\\.\\s*"}',
        "brace.json": rb'{"pattern": "a\\.\\d{3}"}',
        "drive_without_separator.json": rb'{"p": "\\\\.\\C:"}',
    }
    assert _scan(tmp_path, {**devices, **regexes}) == list(devices)


def test_a_fixture_that_is_not_valid_utf8_is_still_scanned(tmp_path):
    # The recorder never writes one, but a hand-edited or binary-corrupted fixture must not make
    # the scan raise (and so skip the file) or hide a prefix next to the bad byte.
    planted = {"bad.json": b'{"p": "\xff", "output": "\\\\?\\C:\\repo"}'}
    assert _scan(tmp_path, planted) == ["bad.json"]


def _recorder_repo(root: Path, layout: str, callers: dict[str, str]) -> Path:
    lib = root / "rust" / "ds-golden" / "src" / "lib.rs"
    lib.parent.mkdir(parents=True)
    lib.write_text(layout, encoding="utf-8")
    for rel, source in callers.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return root


def test_the_recorder_directory_tripwires_fail_when_broken(tmp_path):
    ten = [f"rust/ds-c{n}/tests/golden" for n in range(10)]
    files = [f"{d}/a.json" for d in ten]
    # Enough directories, each holding a scanned file: passes.
    assert_scan_covers_recorder_directories(ten, files)
    # A recorder directory with no scanned file is refused (the coverage assertion).
    try:
        assert_scan_covers_recorder_directories(ten, files[1:])
    except AssertionError as refused:
        assert ten[0] in str(refused)
    else:
        raise AssertionError("a recorder directory the scan does not see was accepted")
    # One fewer directory than the floor is refused, even when every one of them is covered.
    try:
        assert_scan_covers_recorder_directories(ten[1:], files[1:])
    except AssertionError as refused:
        assert "no longer sees callers" in str(refused)
    else:
        raise AssertionError("fewer recorder directories than the floor was accepted")

    # A recorder that no longer writes `<crate dir>/tests/golden/` is refused.
    call = 'let w = golden(env!("CARGO_MANIFEST_DIR"), "a", &i, f);\n'
    moved = _recorder_repo(
        tmp_path / "moved",
        'Path::new(crate_dir).join("fixtures")\n',
        {"rust/ds-x/tests/p.rs": call},
    )
    try:
        recorder_output_directories(moved)
    except AssertionError as refused:
        assert "no longer writes" in str(refused)
    else:
        raise AssertionError("a changed recorder layout was accepted")

    # Every crate is searched, `ds-cli` included; `ds-golden` itself and `target` are the only
    # two skipped (their calls are the recorder's own definition and build output).
    layout = 'Path::new(crate_dir)\n.join("tests")\n.join("golden")\n'
    odd = 'let w = golden(other_dir, "a", &i, f);\n'
    repo = _recorder_repo(
        tmp_path / "crates",
        layout,
        {
            "rust/ds-cli/src/compat/pulse.rs": call,
            "rust/ds-x/tests/p.rs": call,
            "rust/ds-golden/src/other.rs": odd,
            "rust/target/debug/build.rs": odd,
        },
    )
    assert recorder_output_directories(repo) == [
        "rust/ds-cli/tests/golden",
        "rust/ds-x/tests/golden",
    ]
