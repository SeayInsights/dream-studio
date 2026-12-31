from __future__ import annotations

import re
import subprocess
from pathlib import Path

from core.work_orders.artifacts import VALID_KINDS

REPO = Path(__file__).resolve().parents[2]
POLICY = Path("docs/contracts/file-structure-authority-policy.md")


def _policy_text() -> str:
    return POLICY.read_text(encoding="utf-8")


def test_file_structure_policy_documents_repo_and_meta_locations() -> None:
    policy = _policy_text()

    for required in (
        "## Canonical Repo-Owned Locations",
        "`docs/contracts/`",
        "`docs/operations/`",
        "`docs/architecture/`",
        "`core/`",
        "`interfaces/`",
        "`tests/`",
        "`schemas/`",
        "## Generated Local Meta Locations",
        "`~/.dream-studio/meta/audit/`",
        "Generic public docs should use portable paths.",
    ):
        assert required in policy


def test_file_structure_policy_places_work_order_records_in_the_authority() -> None:
    policy = _policy_text()

    for required in (
        "## Work Order Records",
        "`business_work_orders`",
        "`business_tasks`",
        "`business_work_order_artifacts`",
        "`finding.recorded`",
        "`ds files write --work-order <work-order-id>`",
        "`security/review_report.yaml`",
        "`security/release_gate.yaml`",
        "no directory of per-Work-Order files is canonical",
    ):
        assert required in policy
    # Every artifact kind the policy names is a kind the authority accepts.
    for kind in re.findall(r"kind `(\w+)`", policy):
        assert kind in VALID_KINDS, kind


def test_file_structure_policy_names_no_per_work_order_file_shape() -> None:
    policy = _policy_text()

    for removed in (
        "approval.json",
        "operator_decision.json",
        "request.json",
        "mutation_validation_evidence",
        "security/findings/",
        "accepted_risks/<risk-id>.yaml` under",
        "`approvals/`",
        "`projections/`",
        "`evals/`",
    ):
        assert removed not in policy, removed


def test_file_structure_policy_documents_authority_guardrails() -> None:
    policy = _policy_text()

    for required in (
        "## Generated-Vs-Canonical Authority Rules",
        "## Duplicate Contract Location Rules",
        "## Target-Repo Artifact Leakage Rules",
        "A generated artifact in a canonical source location does not become canonical by placement alone.",
        "Do not create parallel contract trees.",
        "must not leak target repository artifacts",
    ):
        assert required in policy


def test_file_structure_policy_documents_future_work_order_checklist() -> None:
    policy = _policy_text()

    for required in (
        "Is this artifact canonical source or generated projection?",
        "Does the artifact use the correct format?",
        "Does the artifact live in the correct location?",
        "Is the artifact allowed to be committed?",
        "Is this repo-owned, local-meta-owned, target-repo-owned, or generated?",
        "Does this create a duplicate authority path?",
        "Does this leak target-repo artifacts into Dream Studio?",
        "Does this require schema validation now or later?",
        "Are forbidden paths excluded?",
    ):
        assert required in policy


def test_file_structure_policy_aligns_with_referenced_contracts() -> None:
    policy = _policy_text()

    for required_ref in (
        "docs/contracts/artifact-format-policy.md",
        "docs/contracts/security-review-report-artifact-contract.md",
    ):
        assert required_ref in policy
        assert Path(required_ref).is_file()


# ---------------------------------------------------------------------------------------------------
# No document names a work-order storage path that no code writes (DEF-74)
# ---------------------------------------------------------------------------------------------------

_CODE_SUFFIXES = (".py", ".rs")
_DOC_SUFFIXES = (".md", ".mdx", ".rst", ".txt", ".yaml", ".yml", ".mmd")
# `<path>/work-orders/`: group 1 is the path before `work-orders/`, whose last directory is the
# one the Work Order directories hang from.
_WORK_ORDER_DIR = re.compile(r"((?:[^\s/\\`'\"()\[\]=|]+[/\\])*)work-orders[/\\]")


def _tracked(*suffixes: str) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO, capture_output=True, check=True
    ).stdout
    names = (n for n in out.decode("utf-8").split("\0") if n)
    return sorted(n for n in names if n.endswith(suffixes))


def _is_test_or_generated(name: str) -> bool:
    parts = name.split("/")
    return (
        parts[0] == "tests"
        or (parts[0] == "rust" and bool({"tests", "golden", "target"} & set(parts)))
        or parts[:2] == ["canonical", "python-removal"]
    )


def _parent_of(match: re.Match[str]) -> str:
    """The last directory before `work-orders/` ('' when the path starts there)."""
    chain = match.group(1).rstrip("/\\")
    return re.split(r"[/\\]", chain)[-1] if chain else ""


def _roots_code_hangs_work_order_directories_from() -> set[str]:
    """Where the code says it keeps `work-orders/<id>/`: the directory named before
    `work-orders/` in every non-test Python and Rust source. A pattern (a `*` in the
    path) matches paths it does not name, so it is a deny list entry and not a store."""
    roots: set[str] = set()
    for name in _tracked(*_CODE_SUFFIXES):
        if _is_test_or_generated(name):
            continue
        text = (REPO / name).read_text(encoding="utf-8", errors="replace")
        for m in _WORK_ORDER_DIR.finditer(text):
            if "*" not in m.group(0) and _parent_of(m):
                roots.add(_parent_of(m))
    return roots


def _stale_work_order_paths(docs: dict[str, str], roots: set[str]) -> list[str]:
    stale = []
    for name, text in sorted(docs.items()):
        for lineno, line in enumerate(text.splitlines(), 1):
            for m in _WORK_ORDER_DIR.finditer(line):
                parent = _parent_of(m)
                if parent and parent not in roots:
                    stale.append(f"{name}:{lineno}: {m.group(0)}")
    return stale


def test_no_document_names_a_work_order_storage_path_no_code_writes() -> None:
    roots = _roots_code_hangs_work_order_directories_from()
    # The derivation must see the real store, or it would pass over a tree that names none.
    assert ".planning" in roots, roots

    docs = {
        n: (REPO / n).read_text(encoding="utf-8", errors="replace")
        for n in _tracked(*_DOC_SUFFIXES)
        if not _is_test_or_generated(n)
    }
    assert _stale_work_order_paths(docs, roots) == []


def test_a_planted_stale_work_order_path_is_found_and_a_real_one_is_not() -> None:
    roots = _roots_code_hangs_work_order_directories_from()
    planted = {
        "docs/a.md": "Evidence: `~/.dream-studio/meta/work-orders/<id>/security/review_report.yaml`.",
        "docs/b.yaml": "refs:\n  - .dream-studio/meta/work-orders/*/approvals/approval.json\n",
        "docs/d.md": "Windows: ~\\.dream-studio\\meta\\work-orders\\<id>\\evidence",
        "docs/c.md": "Gate reads .planning/work-orders/<id>/security-scan.md; logical `work-orders/<id>/`.",
    }
    found = _stale_work_order_paths(planted, roots)
    assert [f.split(": ")[0] for f in found] == [
        "docs/a.md:1",
        "docs/b.yaml:2",
        "docs/d.md:1",
    ]
