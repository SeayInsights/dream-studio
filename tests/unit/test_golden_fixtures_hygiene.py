r"""No recorded golden fixture holds a Windows extended-length path.

`ds_golden::repo_root()` used to answer `\\?\C:\...` on Windows because it canonicalised, and
anything a test recorded from a path under it carried that prefix into the committed fixture:
a golden recorded on Windows then differed from one recorded on Linux or macOS. The root is a
plain path now (`repo_root_has_no_extended_length_prefix` in
`rust/ds-doors/tests/reference_harness.rs`); this is the other half, a check over what is
actually committed, so a fixture recorded through some other path cannot bring the prefix back.

A fixture is JSON, so the prefix appears either raw (`\\?\C:`) or escaped (`\\\\?\\C:`).
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# A file below any `tests/golden*` directory (`tests/golden`, `tests/golden_inputs`, ...).
_GOLDEN_PATH = re.compile(r"(?:^|/)tests/golden[^/]*/")
# `\\?\` as written in a source or raw string, `\\\\?\\` as JSON escapes it, `//?/` as Windows
# also accepts it.
_EXTENDED_LENGTH = re.compile(rb"(?:\\{4}|\\{2}|//)\?(?:\\{2}|\\|/)")


def tracked_golden_files(repo: Path = REPO_ROOT) -> list[str]:
    """Every tracked file under a `tests/golden*` directory, as repo-relative posix paths."""
    listed = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z"],
        check=True,
        capture_output=True,
    ).stdout.decode("utf-8")
    return [p for p in listed.split("\0") if p and _GOLDEN_PATH.search(p)]


def files_with_extended_length_path(root: Path, relative_paths: list[str]) -> list[str]:
    """The files among ``relative_paths`` (under ``root``) that contain the prefix."""
    return [rel for rel in relative_paths if _EXTENDED_LENGTH.search((root / rel).read_bytes())]


def test_no_golden_contains_an_extended_length_path():
    golden = tracked_golden_files()
    assert golden, "found no tracked golden fixture: the search no longer sees them"
    offenders = files_with_extended_length_path(REPO_ROOT, golden)
    assert not offenders, (
        "a recorded golden holds a Windows extended-length path (\\\\?\\); fix the "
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
    source = REPO_ROOT / tracked_golden_files()[0]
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
