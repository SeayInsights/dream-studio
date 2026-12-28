"""The volatile-value rules of `rust/ds-cli/tools/ds_reference.py`.

The reference records what Python prints for the golden fixtures of `local_reads_parity`.
Three printed values differ run to run or host to host, so `normalize` replaces them with
placeholders; these tests pin that it replaces only a value that is what it claims to be, and
that any other difference survives to fail the comparison.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[2] / "rust" / "ds-cli" / "tools" / "ds_reference.py"
_spec = importlib.util.spec_from_file_location("ds_reference_under_test", TOOL)
assert _spec and _spec.loader
ref = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ref)

TOKEN = "A" * 43


def dump(doc: object) -> str:
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def _home_with_token(tmp_path: Path, stored: object) -> Path:
    path = tmp_path / ref.TOKEN_FILE
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"token": stored}), encoding="utf-8")
    return tmp_path


def test_a_minted_token_that_is_the_stored_one_is_replaced(tmp_path: Path) -> None:
    root = _home_with_token(tmp_path, TOKEN)
    out = ref.normalize(
        {"volatile": ["minted_token"]}, dump({"created": True, "ok": True, "token": TOKEN}), root
    )
    assert json.loads(out) == {"created": True, "ok": True, "token": "<minted token>"}


@pytest.mark.parametrize(
    "printed, stored",
    [
        ({"created": True, "ok": True, "token": TOKEN}, "B" * 43),  # not the stored token
        ({"created": True, "ok": True, "token": "short"}, "short"),  # not a minted shape
        ({"created": False, "ok": True, "token": TOKEN}, TOKEN),  # not a mint
    ],
)
def test_anything_else_is_left_as_printed(tmp_path: Path, printed: dict, stored: str) -> None:
    root = _home_with_token(tmp_path, stored)
    text = dump(printed)
    assert ref.normalize({"volatile": ["minted_token"]}, text, root) == text


def test_the_interpreter_path_is_replaced_in_both_spellings(tmp_path: Path) -> None:
    text = dump({"a": sys.executable, "b": "elsewhere/python"})
    out = ref.normalize({"volatile": ["interpreter"]}, text, tmp_path)
    assert json.loads(out) == {"a": "<python>", "b": "elsewhere/python"}


def _capabilities(backend: str, claude: str | None = None) -> dict:
    matrices = {"claude_wsl": {"m": "wsl"}, "claude_docker": {"m": "docker"}}
    return {
        "data": {
            "default_provider_isolation": backend,
            "default_check_isolation": backend,
            "provider_capabilities": {
                **matrices,
                "claude": matrices[f"claude_{claude or backend}"],
            },
        }
    }


def test_the_host_backend_fields_are_replaced_when_they_are_the_hosts(tmp_path: Path) -> None:
    host = "wsl" if os.name == "nt" else "docker"
    out = json.loads(
        ref.normalize({"volatile": ["host_backend"]}, dump(_capabilities(host)), tmp_path)
    )
    data = out["data"]
    assert data["default_provider_isolation"] == data["default_check_isolation"] == ref.HOST_BACKEND
    assert data["provider_capabilities"]["claude"] == ref.HOST_BACKEND
    assert data["provider_capabilities"]["claude_wsl"] == {"m": "wsl"}  # the rest is kept


@pytest.mark.parametrize("which", ["not the host's", "defaults disagree", "wrong matrix"])
def test_a_document_that_does_not_carry_the_hosts_backend_is_left_as_printed(
    tmp_path: Path, which: str
) -> None:
    host = "wsl" if os.name == "nt" else "docker"
    other = "docker" if host == "wsl" else "wsl"
    doc = _capabilities(other if which == "not the host's" else host)
    if which == "defaults disagree":
        doc["data"]["default_check_isolation"] = other
    if which == "wrong matrix":
        doc = _capabilities(host, claude=other)
    text = dump(doc)
    assert ref.normalize({"volatile": ["host_backend"]}, text, tmp_path) == text


def test_an_unknown_kind_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        ref.normalize({"volatile": ["nope"]}, "{}", tmp_path)
