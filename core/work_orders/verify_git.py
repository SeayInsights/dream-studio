"""Git evidence collection for work-order verify.

WO-GF-WO-LIFECYCLE: split from ``core/work_orders/verify.py``. Holds the
git-commit collection (multi-pattern search + branch fallback), the
authority-evidence fallback summary, and migration-file discovery in a diff.
No logic changes — extracted verbatim from the original module.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

# ── Git diff collection ─────────────────────────────────────────────────────────


from typing import Callable

from core.work_orders.diff_condense import condense, git_blob_reader
from core.work_orders.project_roots import ProjectRoots, git_kind

# WO 654a54d7 task 3 -- THE DECISION, recorded rather than left implicit.
#
# Two selectors exist for "which commits is this verdict about", and the repo ran both
# with neither chosen. Message-grep (`_collect_git_commits`, below) reads commit prose an
# author may forget to write. A branch range against the recorded delivery boundary reads
# state the machine stamps. They fail in opposite directions: grep MISSES a fix commit
# that does not name its work order, and a range INCLUDES a neighbour's work that merely
# shares a branch.
#
# CHOSEN: the recorded delivery boundary is primary, and message-grep is the fallback for
# work orders that predate boundary stamping. Grounds, both measured in this repo rather
# than argued:
#
#   - The range's failure is BOUNDED and already has a remedy. 3e6cf265 assembled 217,524
#     chars of three work orders' changes, and `attributed_diff` now removes commits
#     positively claimed by another closed boundary.
#   - The grep's failure is UNBOUNDED and silent. On 2026-09-11 a verify graded three
#     commits ending at abd32796 while the commits fixing its findings sat unseen on the
#     same branch, and the verdict recorded `graded_commits: []` -- there is no remedy an
#     author can apply after the fact except rewriting history.
#   - A squash merge destroys the grep's input by design. The repo's own docs say the id
#     never survives a squash, so the fallback cannot be the primary for any merged work.
#
# Message-grep is NOT deleted: work orders started before boundaries were stamped have no
# start commit, and for those a grep is the only locator there is. It stays a documented
# fallback with a known failure mode rather than an unexamined equal.


def _collect_git_commits(
    source_root: Path, work_order_id: str, title: str | None = None
) -> str | None:
    """Collect commit diffs referencing this work order.

    Searches git history using multiple patterns so squash-merged WOs are still
    found even when the commit subject does not carry the UUID:

    1. Full UUID (``work_order_id``) — exact match.
    2. Short 8-char id (``work_order_id[:8]``) — legacy and short-log references.
    3. ``Work-Order: <uuid>`` trailer in commit body — squash-merge convention.
    4. WO title token (the part before ' - ', e.g. 'WO-DEBT-I') — squash-merge
       subjects carry the WO name.
    5. Branch name containing the short id — commits reachable from a branch whose
       name includes the WO id fragment.

    Returns None when no pattern matches: callers must treat this as "no evidence",
    NOT as a certified pass and NOT as an auto-score-0 verdict.
    """
    full_id = work_order_id
    short_id = work_order_id[:8]
    trailer_pattern = f"Work-Order: {full_id}"

    # Build ordered pattern list (most precise first).
    patterns: list[str] = [full_id, short_id, trailer_pattern]
    if title:
        token = title.split(" - ")[0].strip()
        if token and token not in patterns:
            patterns.append(token)

    try:
        lines: list[str] = []
        for pattern in patterns:
            log_result = subprocess.run(
                ["git", "log", "--all", "--fixed-strings", f"--grep={pattern}", "--format=%H"],
                cwd=str(source_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            if log_result.stdout.strip():
                lines = log_result.stdout.strip().splitlines()
                break  # Stop at the first pattern that finds commits.

        # Pattern 5: branch-name grep — find branches whose name contains the short id,
        # then collect commits reachable from those branches only (not already found).
        if not lines:
            try:
                branch_result = subprocess.run(
                    ["git", "branch", "--all", "--format=%(refname:short)"],
                    cwd=str(source_root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                )
                matching_branches = [
                    b.strip()
                    for b in branch_result.stdout.splitlines()
                    if short_id in b or full_id in b
                ]
                for branch in matching_branches[:3]:
                    log_result = subprocess.run(
                        ["git", "log", branch, "--format=%H", "--max-count=20"],
                        cwd=str(source_root),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=15,
                    )
                    if log_result.stdout.strip():
                        lines = log_result.stdout.strip().splitlines()
                        break
            except Exception:
                pass  # Branch lookup is best-effort; fall through to None.

        if not lines:
            return None

        diff_parts: list[str] = []
        for commit_hash in lines[:10]:
            commit_hash = commit_hash.strip()
            if not commit_hash:
                continue
            show_result = subprocess.run(
                ["git", "show", "--stat", "--patch", "--no-color", commit_hash],
                cwd=str(source_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            # Lockfile churn, generated files and reformatting come out BEFORE the cut, or they spend the 8,000
            # characters this commit gets and the code that follows them is what is lost.
            patch = condense(
                show_result.stdout,
                read_blob=git_blob_reader(source_root),
                summarize_symbols=False,
                ref=commit_hash,
            ).text
            diff_parts.append(f"=== commit {commit_hash} ===\n{patch[:8000]}")
        return "\n\n".join(diff_parts) if diff_parts else None
    except Exception as exc:
        return f"(error collecting git commits: {exc})"


def _authority_evidence(
    work_order_id: str,
    tasks: list[dict[str, Any]],
    ac_results: dict[str, list[dict[str, Any]]],
) -> tuple[str, bool]:
    """Summarize the WO's authority-side evidence for grading without a git diff.

    Returns (evidence_text, has_passing_executable_check). The executable AC
    results (SQL-CHECK/TEST-CHECK) are objective, authority-recorded
    proof the work is done — the certification basis when git evidence is absent
    (WO-FIX-VERIFY-GATE). has_passing_executable_check gates certification: with
    NO executable check at all there is nothing objective to certify, so the
    caller keeps the unreviewable path (no false-done).
    """
    has_passing = False
    lines = [
        f"AUTHORITY EVIDENCE for work order {work_order_id[:8]} (no git-diff context available):",
        "",
    ]
    for t in tasks:
        checks = ac_results.get(t["title"], [])
        lines.append(f"- [{t['status']}] {t['title']}")
        for c in checks:
            verdict = "PASS" if c.get("passed") else "FAIL"
            if c.get("passed"):
                has_passing = True
            lines.append(f"    {c.get('kind', 'CHECK')} {verdict}: {c.get('expr', '')}")
    return "\n".join(lines), has_passing


def deterministic_failures(
    ac_results: dict[str, list[dict[str, Any]]] | None,
) -> list[dict[str, Any]]:
    """The executable acceptance checks that RAN and FAILED, as ``{task, kind, expr, error}``.

    These are the work order's own criteria, evaluated by this process, so a failure is a verdict on the work and
    no grader's reading of the diff can change it. A check that never reached the work (a pytest usage error or no
    tests collected: ``unaddressed``) or that could not be executed at all (a timeout, a missing command:
    ``executed`` is False) says nothing about the work and is not counted.
    """
    failures: list[dict[str, Any]] = []
    for task, checks in (ac_results or {}).items():
        for c in checks:
            if c.get("passed") or c.get("unaddressed") or c.get("executed") is False:
                continue
            failures.append(
                {
                    "task": task,
                    "kind": c.get("kind", "CHECK"),
                    "expr": c.get("expr", ""),
                    "error": c.get("error"),
                }
            )
    return failures


def _find_migration_files(source_root: Path, git_diff: str) -> list[Path]:
    """Return migration SQL files referenced in the git diff.

    The filename portion comes from untrusted git-diff text, so each candidate is
    resolved and confirmed to live inside the migrations directory — a crafted
    ``../`` segment cannot escape it (defense in depth; WO-GATE-HARDEN-CLEANUP).
    """
    import re

    source_root = Path(source_root)
    migrations_dir = (source_root / "core" / "event_store" / "migrations").resolve()
    found: list[Path] = []
    for match in re.finditer(r"core/event_store/migrations/(\S+\.sql)", git_diff):
        candidate = source_root / "core" / "event_store" / "migrations" / match.group(1)
        resolved = candidate.resolve()
        if not resolved.is_relative_to(migrations_dir):
            continue
        if resolved.is_file() and resolved not in found:
            found.append(resolved)
    return found


# WO-MULTIROOT-REVIEW task 3: collect evidence from EVERY root, and record which ones
# answered.
#
# Before this, verify collected from exactly one root:
#     _search_root = resolve_project_root(work_order_id, db_path) or source_root
#
# For Fulcrum -- a working folder holding 6 repositories and 29 worktrees, with no .git
# of its own -- that single call found nothing, and all 28 open Fulcrum work orders were
# graded with no diff at all. A verdict that silently graded 1 of 6 repositories is
# worse than one that says so, because "no violations found" and "nothing was read" are
# indistinguishable in the output.
#
# The provenance is the deliverable as much as the diff is. Each root reports whether it
# contributed, and an empty result is attributed: unreadable, not a repository, or read
# fine and simply had no commits for this work order. Those are three different facts and
# only one of them is a problem.


# WO-MULTIROOT-REVIEW task 7: the evidence ladder, stated in the order it is tried.
#
# "No git" is an ORDINARY SUPPORTED CASE here, not a fallback: an end user may be working
# in a folder that was never a repository, and that is not a defect to route around.
#
# Named on the verdict because the rungs are not equally strong. A recorded diff shows what
# this work order DID; the boundary files' current contents show only what the code IS. A
# verdict grading the second while reading like the first is exactly the absent-looks-clean
# failure this milestone exists to remove -- so the reader is told which one they have.
EVIDENCE_LAYERS: tuple[tuple[str, str], ...] = (
    (
        "recorded_boundary_with_tree_context",
        "the recorded delivery boundary is the attribution source; a clean branch's"
        " net comparison with its remote default branch is supplemental current-tree context",
    ),
    (
        "recorded_delivery_boundary",
        "the work order's stamped delivery boundary -- its commit range, else the "
        "boundary-scoped working tree, else the current contents of its boundary files "
        "(the last of those needs no VCS, and shows current state rather than the change)",
    ),
    (
        "commit_search_union",
        "commits referencing this work order, searched across every root the project "
        "resolves to",
    ),
    (
        "authority_executable_checks",
        "the work order's own executable acceptance criteria and their recorded results",
    ),
    (
        "none",
        "no layer produced evidence -- reported unreviewable, never a certified pass",
    ),
)

_EVIDENCE_LAYER_NOTES = dict(EVIDENCE_LAYERS)


def final_branch_tree_diff(*, repo_root: Path) -> tuple[str | None, str | None]:
    """Return a supplemental current-tree comparison when Git can read it.

    Commit-by-commit evidence includes changes later reverted by a merge. The
    net comparison shows which paths differ from the current default branch,
    but cannot alone establish work-order attribution: that ref may move before
    or after the work-order start. The caller must keep the recorded boundary.
    """

    def git(*args: str) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                ["git", *args],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return None

    default = git("symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    if default is None or default.returncode != 0:
        return None, "remote default branch unavailable"
    default_ref = default.stdout.strip()
    if not default_ref.startswith("refs/remotes/origin/"):
        return None, "remote default branch is invalid"
    ancestor = git("merge-base", "--is-ancestor", default_ref, "HEAD")
    if ancestor is None or ancestor.returncode != 0:
        return None, "remote default branch is not an ancestor of HEAD"
    status = git("status", "--porcelain")
    if status is None or status.returncode != 0 or status.stdout.strip():
        return None, "working tree is not clean or could not be read"

    # Keep this context compact: falsification has a 60K input budget, and a
    # full tree diff placed before the primary boundary could consume all of it.
    diff = git("diff", "--name-status", f"{default_ref}..HEAD")
    if diff is None or diff.returncode != 0:
        return None, "final branch tree could not be read"
    manifest = diff.stdout.strip() or "(no paths differ from the remote default branch)"
    truncated = len(manifest) > 12_000
    if truncated:
        manifest = manifest[:12_000].rsplit("\n", 1)[0] + "\n(manifest truncated)"
    return (
        f"=== final branch tree changed paths {default_ref}..HEAD ===\n" f"{manifest}\n",
        "supplemental current-tree comparison; branch base is not work-order scope"
        + ("; path manifest truncated" if truncated else ""),
    )


def evidence_layer_note(layer: str) -> str:
    """What a named evidence layer means, for a reader who has only the verdict."""
    return _EVIDENCE_LAYER_NOTES.get(layer, f"unrecognised evidence layer: {layer!r}")


def choose_locator(boundary_diff, collect_union):
    """Pick ONE locator: the recorded range REPLACES the commit grep, never joins it.

    Returns ``(diff, root_provenance, evidence_layer)``.

    WHY THIS IS A FUNCTION AND NOT AN IF/ELSE INLINE. The property -- range replaces grep
    -- was guarded by a test that grepped verify_work_order's SOURCE for
    ``"_boundary_diff or _collect_git_commits("``. A refactor rewrote that ``or`` into an
    if/else and the guard broke without the behaviour changing, so I replaced it with a
    test that patched ``collect_union_evidence`` and then called ``boundary_diff_text`` --
    which is not the function that chooses. ``assert called == []`` could never fail.

    A brittle guard became a vacuous one, and I described the replacement as stronger. The
    review on this work order caught it. The choice now lives somewhere a test can drive
    directly, which is what makes the assertion able to fail.

    Concatenating both locators was tried and rejected: for any work order whose commits
    DO mention it, both layers return the same commits and the grader input roughly
    doubles -- a universal cost for a conditional benefit, charged to a budget that
    already timed a grader out at 360s on 217,524 chars.
    """
    if boundary_diff:
        return boundary_diff, [], "recorded_delivery_boundary"
    diff, provenance = collect_union()
    return diff, provenance, ("commit_search_union" if diff else "none")


def collect_union_evidence(
    work_order_id: str,
    roots: "ProjectRoots",
    *,
    title: str | None = None,
    fallback_root: Path | None = None,
    collector: Callable[..., str | None] | None = None,
) -> tuple[str | None, list[dict[str, object]]]:
    """Return ``(combined_diff, provenance)`` across every root of a project.

    ``combined_diff`` is None when NO root produced evidence -- preserving the existing
    contract that None means "no evidence", never a certified pass and never an
    auto-zero. When several roots contribute, each block is labeled with its root so a
    grader reading the diff can tell which repository a change came from.

    ``provenance`` has one entry per root plus one per unreachable declared path, each
    carrying ``root``, ``kind``, ``contributed`` and ``reason``. A caller records it on
    the verdict; nothing here decides a score.
    """
    collect = collector or _collect_git_commits
    parts: list[str] = []
    provenance: list[dict[str, object]] = []
    # THE FALLBACK THIS DROPPED, RESTORED. The single-root code it replaced read
    # ``resolve_project_root(...) or source_root``, and that ``or`` was load-bearing: a
    # work order whose project declares no path resolves to ZERO roots, so iterating
    # roots.roots collected nothing and the parent's diff vanished from the grader input
    # entirely. Caught by test_closed_child_diffs_join_parent_evidence, whose child
    # remediation evidence still arrived while the parent's own change did not -- the
    # worst shape of this bug, since a verdict built on remediation alone looks
    # substantive.
    #
    # project_roots.py already documents this as the one defensible fallback: a project
    # with no usable path is a Dream-Studio-self work order, where the caller's own root
    # IS the right place to look. Recorded in provenance as a fallback so a reader can
    # tell it from a declared root.
    search_roots = list(roots.roots)
    used_fallback = False
    if not search_roots and fallback_root is not None:
        search_roots = [Path(fallback_root)]
        used_fallback = True

    multi = len(search_roots) > 1

    for root in search_roots:
        kind = git_kind(root) or "unversioned"
        entry: dict[str, object] = {"root": str(root), "kind": kind, "contributed": False}
        if used_fallback:
            entry["fallback"] = True
            entry["kind"] = f"{kind} (caller's root; the project declared none)"
        try:
            diff = collect(root, work_order_id, title=title)
        except Exception as exc:  # a broken root must not lose the readable ones
            entry["reason"] = f"could not be read: {type(exc).__name__}: {exc}"
            provenance.append(entry)
            continue

        if diff:
            entry["contributed"] = True
            entry["chars"] = len(diff)
            entry["reason"] = "commits found for this work order"
            parts.append(f"=== evidence from root {root} ===\n{diff}" if multi else diff)
        elif kind == "unversioned":
            entry["reason"] = (
                "not a git repository -- git evidence is unavailable here, which is not "
                "the same as no work having been done"
            )
        else:
            entry["reason"] = "read successfully; no commits reference this work order"
        provenance.append(entry)

    for path, why in roots.unreachable:
        provenance.append(
            {"root": str(path), "kind": "unreachable", "contributed": False, "reason": why}
        )

    if not roots.roots and not used_fallback:
        provenance.append(
            {
                "root": str(roots.declared) if roots.declared else "(none declared)",
                "kind": "none",
                "contributed": False,
                "reason": roots.reason or "the project resolved to no usable root",
            }
        )

    return ("\n\n".join(parts) if parts else None), provenance


def union_evidence_summary(provenance: list[dict[str, object]]) -> str:
    """One line an operator can read without opening the verdict JSON.

    Says the ratio first, because "1 of 6" is the fact that was invisible.
    """
    if not provenance:
        return "no roots were examined"
    contributed = [p for p in provenance if p.get("contributed")]
    total = len([p for p in provenance if p.get("kind") != "unreachable"])
    head = f"{len(contributed)} of {total} root(s) contributed evidence"
    if not contributed:
        reasons = {str(p.get("reason", "")) for p in provenance}
        return head + " -- " + "; ".join(sorted(r for r in reasons if r))
    names = ", ".join(Path(str(p["root"])).name for p in contributed)
    return f"{head}: {names}"
