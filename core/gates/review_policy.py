"""Declare and select seat-free review criteria.

This module does not admit a review. Evidence replay and admission must run in
the harness's contained runtime before these criteria become a gate.
"""

from __future__ import annotations

import ast
import fnmatch
import logging
import re
from pathlib import Path, PureWindowsPath
from typing import Any

import yaml

POLICY = Path(__file__).resolve().parents[2] / "canonical" / "policies" / "review_checks.yaml"
_DIFF_PATH = re.compile(
    r'^diff --git (?:"a/((?:\\.|[^"])*)"|a/(.*?)) (?:"b/((?:\\.|[^"])*)"|b/(.*))$',
    re.MULTILINE,
)
_PY_MODULE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+")
METHODS = frozenset(
    {
        "enumerate_paired_sites",
        "prove_the_break",
        "fetch_authoritative_docs",
        "verify_cited_records",
    }
)
_LOG = logging.getLogger(__name__)


def load_checks(path: Path = POLICY) -> list[dict[str, Any]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError(f"unsupported review policy version: {path}")
    checks = data.get("checks")
    if not isinstance(checks, list) or not checks:
        raise ValueError(f"review policy has no checks: {path}")
    required_count = data.get("required_count")
    if type(required_count) is not int or required_count < 1 or len(checks) != required_count:
        raise ValueError(f"review policy check count does not match its header: {path}")
    if any(not isinstance(check, dict) for check in checks):
        raise ValueError(f"review policy has a non-mapping check: {path}")
    ids = [check.get("id") for check in checks]
    if any(not isinstance(value, str) or not value.strip() for value in ids) or len(ids) != len(
        set(ids)
    ):
        raise ValueError(f"review policy has duplicate or invalid check ids: {path}")
    for check in checks:
        if (
            not isinstance(check.get("question"), str)
            or not check["question"].strip()
            or not any(check.get(key) for key in ("detector", "eval", "judgment"))
        ):
            raise ValueError(f"review check has no question or method: {check.get('id')}")
        if "seat" in check or "model" in check:
            raise ValueError(f"review check assigns a reviewer: {check.get('id')}")
        if any(
            key in check and (not isinstance(check[key], str) or not check[key].strip())
            for key in ("detector", "eval")
        ) or ("judgment" in check and check["judgment"] is not True):
            raise ValueError(f"review check has invalid method: {check.get('id')}")
        scopes = check.get("scope", [])
        if not isinstance(scopes, list) or any(
            not isinstance(scope, str) or not scope for scope in scopes
        ):
            raise ValueError(f"review check has invalid scope: {check.get('id')}")
        methods = check.get("method_requirements", [])
        if not isinstance(methods, list) or any(
            not isinstance(method, str) or method not in METHODS for method in methods
        ):
            raise ValueError(f"review check has unknown method requirement: {check.get('id')}")
    return checks


def changed_paths(diff: str) -> set[str]:
    """Include both sides of renames; any malformed header widens to all checks."""
    paths: set[str] = set()
    lines = diff.splitlines()
    if lines and not diff.endswith("\n") and "diff --git".startswith(lines[-1]):
        _LOG.warning("truncated diff header; selecting the full review policy")
        return set()
    for line in lines:
        if not line.startswith("diff"):
            continue
        match = _DIFF_PATH.fullmatch(line)
        if match is None:
            _LOG.warning("malformed diff header; selecting the full review policy")
            return set()
        for quoted, plain in ((match.group(1), match.group(2)), (match.group(3), match.group(4))):
            if quoted is None:
                decoded = plain
            else:
                try:
                    # Git uses C-style quoting when a path contains spaces or escapes.
                    value = ast.literal_eval('"' + quoted + '"')
                    decoded = value.encode("latin-1").decode("utf-8") if "\\" in quoted else value
                except (SyntaxError, ValueError, UnicodeError):
                    _LOG.warning("unparseable diff path; selecting the full review policy")
                    return set()
            if not decoded:
                _LOG.warning("empty diff path; selecting the full review policy")
                return set()
            paths.add(decoded)
    return paths


def select_checks(diff: str, *, checks: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Select applicable criteria; unknown changed paths trigger the full policy."""
    return select_checks_for_paths(changed_paths(diff), checks=checks)


def select_checks_for_paths(
    paths: set[str], *, checks: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Select checks from a packet's explicit path inventory."""
    checks = checks if checks is not None else load_checks()
    if not paths:
        return checks

    def applies(check: dict[str, Any]) -> bool:
        scopes = check.get("scope") or []
        if not scopes:
            return True
        for pattern in scopes:
            prefix = pattern.removesuffix("/**")
            if pattern.endswith("/**") and any(
                p == prefix or p.startswith(prefix + "/") for p in paths
            ):
                return True
            if any(
                fnmatch.fnmatchcase(p, pattern)
                or (pattern.startswith("**/") and fnmatch.fnmatchcase(p, pattern[3:]))
                for p in paths
            ):
                return True
        return False

    return [check for check in checks if applies(check)]


def prompt_block(checks: list[dict[str, Any]]) -> str:
    """Ask the independent grader every selected question with a structured answer."""
    lines = [
        "Harness review policy. Add review_checks to the same JSON response.",
        "For EACH id below, include one review_checks entry",
        "with id, verdict (pass, not_applicable, finding, or cannot-tell), and concrete evidence.",
        "Use not_applicable only when you inspected the relevant current source and",
        "can explain why the question has no applicable mechanism in this change.",
        "For not_applicable include applicability_reason and inspected_refs (file:line).",
        "For pass include required paired_sites and citations_verified as applicable.",
        "For fetch_authoritative_docs use docs_consulted records with https URL and",
        "a quoted_span copied from the fetched document. Local files do not count.",
        "For prove_the_break use a single pytest test node that passes on current code",
        "and fails after a mutation to a changed production file. Provide counterfactual",
        "with command, exit_code: 1, and mutation: {path, old_text, new_text}.",
        "A finding or cannot-tell blocks admission. Do not invent evidence.",
    ]
    for check in checks:
        methods = ", ".join(check.get("method_requirements") or [])
        lines.append(f"- {check['id']}: {check['question']}")
        if check.get("signature"):
            lines.append(f"  Failure pattern: {check['signature']}")
        lines.append(f"  Method: {methods or 'inspect the diff and current tree'}")
    return "\n".join(lines)


def answer_failures(checks: list[dict[str, Any]], answers: Any) -> list[str]:
    """Missing, repeated, or unsupported answers cannot certify a review."""
    if not isinstance(answers, list):
        return ["independent grader supplied no review_checks answers"]
    expected = {check["id"] for check in checks}
    by_id = {check["id"]: check for check in checks}
    seen: set[str] = set()
    failures: list[str] = []
    for answer in answers:
        check_id = answer.get("id") if isinstance(answer, dict) else None
        if not isinstance(check_id, str) or check_id not in expected:
            failures.append("unknown or malformed review check answer")
            continue
        if check_id in seen:
            failures.append(f"duplicate review check answer: {check_id}")
        seen.add(check_id)
        verdict = answer.get("verdict")
        if verdict == "not_applicable":
            refs = answer.get("inspected_refs")
            if (
                not str(answer.get("evidence") or "").strip()
                or not str(answer.get("applicability_reason") or "").strip()
                or not isinstance(refs, list)
                or not refs
                or not all(isinstance(ref, str) and ref.strip() for ref in refs)
            ):
                failures.append(f"review check has no evidenced applicability decision: {check_id}")
            continue
        if verdict != "pass" or not str(answer.get("evidence") or "").strip():
            failures.append(f"review check has no evidenced pass: {check_id}")
        methods = by_id[check_id].get("method_requirements") or []
        if "enumerate_paired_sites" in methods:
            sites = answer.get("paired_sites")
            if (
                not isinstance(sites, list)
                or len({str(site).strip() for site in sites if str(site).strip()}) < 2
            ):
                failures.append(f"review check lacks two inspected sites: {check_id}")
        if "prove_the_break" in methods and answer.get("verdict") == "pass":
            counterfactual = answer.get("counterfactual")
            mutation = counterfactual.get("mutation") if isinstance(counterfactual, dict) else None
            if (
                not isinstance(counterfactual, dict)
                or not str(counterfactual.get("command") or "").strip()
                or type(counterfactual.get("exit_code")) is not int
                or counterfactual.get("exit_code") != 1
                or not isinstance(mutation, dict)
                or not all(
                    isinstance(mutation.get(key), str) and mutation[key]
                    for key in ("path", "old_text", "new_text")
                )
            ):
                failures.append(f"review check lacks a counterfactual result: {check_id}")
        if "fetch_authoritative_docs" in methods:
            docs = answer.get("docs_consulted")
            if (
                not isinstance(docs, list)
                or not docs
                or not all(
                    isinstance(doc, dict)
                    and isinstance(doc.get("url"), str)
                    and isinstance(doc.get("quoted_span"), str)
                    and doc["url"].strip()
                    and doc["quoted_span"].strip()
                    for doc in docs
                )
            ):
                failures.append(f"review check lacks consulted documents: {check_id}")
        if "verify_cited_records" in methods:
            citations = answer.get("citations_verified")
            if not isinstance(citations, list) or not any(
                str(citation).strip() for citation in citations
            ):
                failures.append(f"review check lacks verified citations: {check_id}")
    failures.extend(f"review check unanswered: {check_id}" for check_id in sorted(expected - seen))
    return failures


def _declared_file(root: Path, relative: str) -> Path:
    """Locate a policy reference inside the repository without executing it."""
    windows_path = PureWindowsPath(relative)
    if not relative or Path(relative).is_absolute() or windows_path.drive:
        raise ValueError("policy reference must be a relative repository file")
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size > 2_000_000:
        raise ValueError("policy reference is missing, outside the repository, or too large")
    return path


def main() -> int:

    root = POLICY.parents[2].resolve()
    try:
        checks = load_checks()
        for check in checks:
            if check.get("eval"):
                _declared_file(root, str(check["eval"]))
            if check.get("detector"):
                command = str(check["detector"]).split()
                if (
                    len(command) != 3
                    or command[0] not in {"py", "python", "python3"}
                    or command[1] != "-m"
                    or not _PY_MODULE.fullmatch(command[2])
                ):
                    raise ValueError(f"{check['id']}: detector must name a Python module")
                detector = _declared_file(root, command[2].replace(".", "/") + ".py")
                tree = ast.parse(detector.read_text(encoding="utf-8"), filename=str(detector))
                if not any(
                    isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == "main"
                    for node in tree.body
                ):
                    raise ValueError(f"{check['id']}: detector has no main()")
            if check.get("judgment") and not check.get("why"):
                raise ValueError(f"{check['id']}: judgment needs a reason")
    except (OSError, ValueError, SyntaxError, UnicodeError, yaml.YAMLError) as exc:
        print(f"review-policy: BLOCKED -- {exc}")
        return 1
    print(f"review-policy: {len(checks)} checks are declared and resolvable")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
