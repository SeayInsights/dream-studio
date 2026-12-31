"""The Rust port reads the table Python reads, and is held to the same answers.

``rust/ds-install/src/studio_hook.rs`` embeds ``core/health/studio_hook_targets.json`` and
``rust/ds-install/tests/studio_hook_cases.rs`` runs ``studio_hook_cases.json``, the file
``test_studio_hook_command.py`` runs through Python. This test holds the wiring: one table, no
second copy of an entry in Rust, and the cases file read by both.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
_TABLE = _ROOT / "core" / "health" / "studio_hook_targets.json"
_RUST_MODULE = _ROOT / "rust" / "ds-install" / "src" / "studio_hook.rs"
_RUST_DOCTOR = _ROOT / "rust" / "ds-install" / "src" / "doctor.rs"
_RUST_CASES_TEST = _ROOT / "rust" / "ds-install" / "tests" / "studio_hook_cases.rs"
_CASES = Path(__file__).with_name("studio_hook_cases.json")


def _embedded(rust_file: Path, macro: str) -> Path:
    match = re.search(macro + r'!\("([^"]+)"\)', rust_file.read_text(encoding="utf-8"))
    assert match, f"{rust_file.name} does not embed a file with {macro}!"
    return (rust_file.parent / match.group(1)).resolve()


def test_rust_embeds_the_table_python_reads():
    assert _embedded(_RUST_MODULE, "include_str") == _TABLE.resolve()


def test_rust_runs_the_cases_python_runs():
    assert _embedded(_RUST_CASES_TEST, "include_str") == _CASES.resolve()


def test_neither_rust_file_that_matches_carries_a_second_copy_of_an_entry():
    table = json.loads(_TABLE.read_text(encoding="utf-8"))
    entries = [
        *table["modules"],
        *table["scripts"],
        *table["hooks_dir_files"],
        *table["hooks_dir_files"].values(),
        *table["one_liner_paths"],
        *table["native_commands"],
        table["retired_stub_marker"],
        table["one_liner"],
    ]
    for rust_file in (_RUST_MODULE, _RUST_DOCTOR):
        text = rust_file.read_text(encoding="utf-8")
        for entry in entries:
            assert entry not in text, f"{rust_file.name} spells {entry!r}: read the table instead"


# An event name is a common word, so it is looked for as a string literal. ``doctor.rs`` reads the
# ``UserPromptSubmit`` event of ``settings.json`` for its own check, which is not a copy of the
# table's list; any other native event it spells, or any one ``studio_hook.rs`` spells, is a copy.
_EVENTS_RUST_MAY_NAME = {_RUST_MODULE: set(), _RUST_DOCTOR: {"UserPromptSubmit"}}


def test_neither_rust_file_that_matches_carries_a_second_copy_of_a_native_event():
    events = json.loads(_TABLE.read_text(encoding="utf-8"))["native_events"]
    assert len(events) >= 2
    for rust_file, allowed in _EVENTS_RUST_MAY_NAME.items():
        text = rust_file.read_text(encoding="utf-8")
        copied = [event for event in events if f'"{event}"' in text and event not in allowed]
        assert not copied, f"{rust_file.name} spells {copied}: read the table instead"
