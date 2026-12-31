"""ds work-order command group — start/close/block/unblock lifecycle transitions.

Split from interfaces/cli/commands/work_order.py (WO-GF-CLI-split). The
facade at interfaces/cli/commands/work_order.py re-exports this module's
private implementation helpers; interfaces/cli/commands/work_order_dispatch.py
holds the (unsplit) ``register()``/``dispatch()`` that route to them.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _work_order_start(
    *,
    work_order_id: str,
    source_root: Path,
    dream_studio_home: Path | None,
    planning_root: Path | None = None,
    accept_no_brief: bool = False,
    in_sequence: bool = False,
    accept_structure: str | None = None,
    checkout_root: Path | None = None,
) -> int:
    """CLI wrapper around `core.work_orders.start.start_work_order`.

    Preserves the legacy operator-terminal behavior: prints a stderr WARNING
    when the work order is UI-typed but lacks a locked design brief; if the
    operator is running interactively (TTY), prompts y/N; otherwise auto-
    accepts (so test fixtures and non-interactive scripts keep working).

    Skills should call `start_work_order(accept_no_brief=...)` directly and
    never go through this CLI surface.
    """

    from core.work_orders.start import read_work_order_brief, start_work_order

    brief_data = read_work_order_brief(
        work_order_id=work_order_id,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    if not brief_data.get("ok"):
        print(json.dumps(brief_data, indent=2))
        return 1

    if brief_data.get("brief_warning") and not accept_no_brief:
        print(
            "WARNING: No locked design brief found. It is strongly recommended to run "
            "website:discover before building UI. Continue anyway? [y/N]",
            file=sys.stderr,
        )
        if sys.stdin.isatty():
            try:
                answer = sys.stdin.readline().strip().lower()
            except OSError:
                # On Windows, stdin may claim isatty()=True but fail on read
                # (WinError 1) in certain pipe/test contexts. Treat as non-interactive.
                answer = ""
            if answer not in ("y", "yes"):
                return 0
        # Non-interactive context (tests, scripts): auto-accept to preserve
        # legacy behavior — the warning is still emitted to stderr.
        accept_no_brief = True

    if checkout_root is None and brief_data.get("status") == "created":
        # The CLI may run from a linked worktree while its installed source and the
        # project's registered path both point elsewhere. Prefer that working tree
        # only when Git proves it belongs to the same registered repository.
        from core.installed_runtime import resolve_installed_runtime_paths
        from core.work_orders.project_roots import resolve_project_roots, validate_checkout

        db_path = resolve_installed_runtime_paths(
            source_root=source_root, dream_studio_home=dream_studio_home
        ).sqlite_path
        declared = resolve_project_roots(work_order_id, db_path).declared
        if declared is not None:
            try:
                checkout_root = validate_checkout(declared, Path.cwd())
                if checkout_root == declared.resolve():
                    checkout_root = None
            except ValueError:
                checkout_root = None
            except RuntimeError as exc:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
                return 1

    result = start_work_order(
        work_order_id=work_order_id,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
        planning_root=planning_root,
        accept_no_brief=accept_no_brief,
        brief_data=brief_data,
        in_sequence=in_sequence,
        accept_structure=accept_structure,
        checkout_root=checkout_root,
    )
    if result.get("ok") and result.get("sequence_warning"):
        print(result["sequence_warning"], file=sys.stderr)
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def _work_order_bind_checkout(
    *,
    work_order_id: str,
    checkout: Path,
    base_commit: str,
    end_commit: str | None,
    reason: str,
    supersede_review: bool,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders.checkout_binding import bind_delivery_checkout

    db_path = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    ).sqlite_path
    try:
        result = bind_delivery_checkout(
            work_order_id,
            checkout=checkout,
            base_commit=base_commit,
            end_commit=end_commit,
            reason=reason,
            db_path=db_path,
            supersede_review=supersede_review,
        )
    except (ValueError, RuntimeError) as exc:
        result = {"ok": False, "error": str(exc), "work_order_id": work_order_id}
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


def _work_order_close(
    *,
    work_order_id: str,
    force: bool = False,
    skip_verify: bool = False,
    source_root: Path,
    dream_studio_home: Path | None,
    planning_root: Path | None = None,
    accept_structure: str | None = None,
    operator_message: str | None = None,
    owner_answer: str | None = None,
    reason_kind: str | None = None,
) -> int:
    """CLI wrapper around `core.work_orders.close.close_work_order`.

    Preserves the legacy operator-terminal behaviour by re-emitting
    `[gate.bypassed] WARNING: <reason>` to stderr from the returned
    `bypassed_gates` list. Skills should call `close_work_order` directly.

    ``accept_structure`` records why this work order may break a structural invariant.
    It is recorded BEFORE the close is attempted, so the close that follows sees the
    exception -- recording it afterwards would need a second close to take effect, which
    is how an escape hatch becomes a thing people run twice without reading.
    """

    from core.work_orders.close import close_work_order

    if accept_structure:
        from core.installed_runtime import resolve_installed_runtime_paths
        from core.work_orders.structural_invariants import record_exception

        db_path = resolve_installed_runtime_paths(
            source_root=source_root, dream_studio_home=dream_studio_home
        ).sqlite_path
        try:
            record_exception(work_order_id, accept_structure, db_path=db_path)
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            return 1

    result = close_work_order(
        work_order_id=work_order_id,
        force=force,
        skip_verify=skip_verify,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
        planning_root=planning_root,
        operator_message=operator_message,
        owner_answer=owner_answer,
        reason_kind=reason_kind,
        # The terminal is where an agent that skipped the instruction would act, so the CLI
        # demands the owner's answer for --force; programmatic callers keep the default.
        require_owner_answer=True,
    )

    if result.get("ok") and result.get("forced") and result.get("bypassed_gates"):
        for reason in result["bypassed_gates"]:
            print(f"[gate.bypassed] WARNING: {reason}", file=sys.stderr)

    # THE ADVISORY IS PRINTED, NOT LEFT IN THE PAYLOAD. close_work_order has returned
    # main_ci_warning since WO 55d02acf and the only thing that surfaced it was a line of
    # skill prose telling the model to print it verbatim -- so whether an operator heard
    # that main was red depended on prose being read. It goes to stderr beside the
    # bypassed gates, which is where this command already puts what must not be missed.
    #
    # ADVISORY, DELIBERATELY. It never changes the exit code: a red main someone else
    # caused must not block this close, and one you caused is the next thing you work on.
    _ci_warning = result.get("main_ci_warning")
    if _ci_warning:
        print(f"[main-ci] {_ci_warning}", file=sys.stderr)

    # THE SAME SHAPE, ONE KEY OVER. close_work_order reports which acceptance criteria
    # were prose rather than something it could execute, and the only thing that surfaced
    # it was a line in the dissolved work-order close mode telling the model to name it.
    # An operator reading "closed" is owed the count of criteria nobody could check.
    #
    # ADVISORY, like the CI warning: prose criteria do not block a close -- admission is
    # where they are refused -- so this never changes the exit code.
    _prose_only = result.get("prose_only_criteria")
    if _prose_only:
        print(
            f"[criteria] {len(_prose_only)} acceptance criterion(a) were prose, not executed:"
            f" {', '.join(str(c) for c in _prose_only)}",
            file=sys.stderr,
        )

    print(json.dumps(result, indent=2))
    if result.get("ok") and result.get("next_block"):
        print(file=sys.stderr)
        print(result["next_block"], file=sys.stderr)
    return 0 if result.get("ok") else 1


def _work_order_verify_run(
    *,
    work_order_id: str,
    action: str,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Run ``close`` or ``verify`` AS a freshly launched verifier run.

    Rule `tests-run-by-a-different-agent`: the gates refuse checks run by an author of the work
    order, by a run nobody launched, or against an author nobody recorded. This is the harness
    door for the runner side. The verifier gets its own run id, a child of whichever run
    launched it, so an author cannot launch a "verifier" and call the result independent: the
    child of an author is still the author's. It takes no force or message argument; those
    stay on ``close``, the operator's own override.
    """
    from core.work_orders.run_identity import launched_run

    with launched_run() as run_id:
        print(f"[verifier-run] {run_id}", file=sys.stderr)
        if action == "verify":
            from interfaces.cli.commands.work_order_query import _work_order_verify

            return _work_order_verify(
                work_order_id=work_order_id,
                source_root=source_root,
                dream_studio_home=dream_studio_home,
            )
        return _work_order_close(
            work_order_id=work_order_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )


def _confirm_challenge(text: str, challenge_id: str) -> bool:
    """Show the challenge and ask the owner to confirm it. Isolated so a test can answer."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    print(text)
    return input("Type the challenge id to confirm, anything else to refuse: ").strip() == (
        challenge_id
    )


def _work_order_challenge(
    *,
    work_order_id: str,
    act: str,
    gates: str | None,
    reason: str | None,
    source_root: Path,
    dream_studio_home: Path | None,
    reason_kind: str | None = None,
) -> int:
    """Write an owner challenge: `close --force` (the gates), `attest` (the reason) or a
    message close (the reason kind and the exact message the operator signs off)."""
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders import owner_challenge

    db_path = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    ).sqlite_path
    result = owner_challenge.issue(
        work_order_id,
        act,
        db_path=db_path,
        gates=[g for g in (gates or "").split(",") if g.strip()],
        reason=reason,
        reason_kind=reason_kind,
    )
    if result.get("ok"):
        cid = result["challenge"]["challenge_id"]
        result["next"] = (
            f"The OWNER now runs, from a terminal: ds work-order challenge-answer"
            f" {work_order_id} {cid}   then the act passes --owner-answer {cid}"
        )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def _work_order_ask_operator(
    *,
    work_order_id: str,
    act: str,
    gates: str | None,
    reason: str | None,
    reason_kind: str | None,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Raise an ask from a chat: a pending record plus the words the agent says to the operator.

    Nothing is confirmed here. The confirmation is `challenge-answer`, which needs a real
    terminal; the ask names that command and says a reply in the chat does not stand in for it.
    """
    from core.config.paths import claude_config_root
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders import harness_prompt, owner_challenge

    db_path = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    ).sqlite_path
    result = owner_challenge.issue(
        work_order_id,
        owner_challenge.ASK_ACTS[act],
        db_path=db_path,
        config_root=claude_config_root(),
        gates=[g for g in (gates or "").split(",") if g.strip()],
        reason=reason,
        reason_kind=reason_kind,
    )
    if result.get("ok"):
        record = result["challenge"]
        result["say_to_operator"] = owner_challenge.ask_text(record, home=dream_studio_home)
        result["harness_prompt"] = harness_prompt.prompt_for(record)
        result["next"] = (
            "Say say_to_operator to the operator, verbatim, and stop. Do not treat any chat"
            " reply as the confirmation. When they have run the command, pass"
            f" --owner-answer {record['challenge_id']} to the act"
            + (
                " (close --force / close --message)."
                if record["act"] != "grant_close"
                else "; for a close grant, run `close --message` with no --owner-answer."
            )
            + " The operator may instead confirm in Claude Code's own prompt: call AskUserQuestion"
            " ONCE with harness_prompt's question, header, options and multiSelect exactly, and"
            " stop. It is a recorded label plus a cross-check of Claude Code's own transcript, not"
            " a security boundary. It is recorded only if the operator has installed the"
            " recording hook (docs/CLI.md), and the act that uses it re-checks the transcript and"
            " refuses unless that transcript shows a person made the permission decision. The"
            " transcript is read from the Claude Code config root this ask was raised under"
            f" ({harness_prompt.pinned_root(record)[0]}), chosen by the process that raised it and"
            " not by the one that closes; if the close is refused as unanswered, use"
            " say_to_operator."
        )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def _work_order_record_prompt_answer(
    *,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Record the operator's pick in an AskUserQuestion prompt. Run by a PostToolUse hook.

    Reads the hook payload on stdin. A question that is not a Dream Studio confirmation is
    acknowledged and ignored (the hook fires for every question); one that is, and does not match
    a pending ask exactly, is refused with the reason: exit 2 with the reason on stderr, which for
    a PostToolUse hook is what Claude Code shows the agent (exit 0 shows it nothing, and another
    non-zero code shows only a "hook failed" notice), so the agent learns to fall back to the
    terminal text. A `Do not` is recorded and exits 0.
    """
    from core.config.paths import claude_config_root
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders import harness_prompt

    if sys.stdin.isatty():
        result = {"ok": False, "error": "reads a PostToolUse hook payload on stdin; none given"}
    else:
        db_path = resolve_installed_runtime_paths(
            source_root=source_root, dream_studio_home=dream_studio_home
        ).sqlite_path
        result = harness_prompt.record(
            sys.stdin.read(harness_prompt.MAX_PAYLOAD + 1),
            db_path=db_path,
            config_root=claude_config_root(),
            project_dir=os.environ.get("CLAUDE_PROJECT_DIR"),
        )
    if result.get("recorded") is not False:  # an unrelated question needs no caveat
        result.setdefault("limit", harness_prompt.LIMIT_NOTE)
    print(json.dumps(result, indent=2))
    if result.get("ok") or result.get("declined"):
        return 0
    print(result.get("error", "refused"), file=sys.stderr)
    return 2


def _work_order_challenge_answer(
    *,
    work_order_id: str,
    challenge_id: str,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """The owner's answer: show the challenge, ask for confirmation at a real terminal."""
    import getpass

    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders import owner_challenge

    db_path = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    ).sqlite_path
    shown = owner_challenge.show(work_order_id, challenge_id, db_path=db_path)
    if not shown.get("ok"):
        print(json.dumps(shown, indent=2))
        return 1
    if not _confirm_challenge(shown["text"] + "\n" + owner_challenge.LIMIT_NOTE, challenge_id):
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "answering needs the owner at a terminal typing the challenge id;"
                    " nothing was answered",
                },
                indent=2,
            )
        )
        return 1
    answered = dict(
        db_path=db_path,
        answered_by=getpass.getuser(),
        nonce=shown["challenge"]["nonce"],
        via="terminal",
    )
    if shown["challenge"]["act"] == "grant_close":
        # The ask is spent and the grant made in one transaction: see close_grant.
        from core.work_orders import close_grant

        result = close_grant.answer_grant_ask(work_order_id, challenge_id, **answered)
    else:
        result = owner_challenge.answer(work_order_id, challenge_id, **answered)
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def _work_order_grant_close(
    *,
    work_order_id: str,
    reason_kind: str,
    reason: str,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """The operator's grant to close this work order in words, for this reason kind.

    Operator-only the same way `challenge-answer` is: it shows what is being permitted and needs
    the work order id typed back at a real terminal, so a caller with no terminal (an agent's
    shell tool) is refused and nothing is written. `close --message` carries no grant; it looks
    one up in the authority.
    """
    import getpass

    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders import close_grant

    db_path = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    ).sqlite_path
    preview = close_grant.describe(
        {"work_order_id": work_order_id, "reason_kind": reason_kind, "reason": reason}
    )
    if not _confirm_challenge(
        preview + f"\nThe 'challenge id' asked for below is this work order's id: {work_order_id}"
        "\n" + close_grant.LIMIT_NOTE,
        work_order_id,
    ):
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "a grant needs the operator at a terminal typing the work order id;"
                    " nothing was granted",
                },
                indent=2,
            )
        )
        return 1
    result = close_grant.grant(
        work_order_id,
        reason_kind,
        reason,
        db_path=db_path,
        granted_by=getpass.getuser(),
        via="terminal",
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def _work_order_delete(
    *,
    work_order_id: str,
    reason: str,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    from core.work_orders.mutations import delete_work_order

    result = delete_work_order(
        work_order_id=work_order_id,
        reason=reason,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def _work_order_block(
    *,
    work_order_id: str,
    reason: str,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    from core.work_orders.mutations import block_work_order

    result = block_work_order(
        work_order_id=work_order_id,
        reason=reason,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def _work_order_unblock(
    *,
    work_order_id: str,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    from core.work_orders.mutations import unblock_work_order

    result = unblock_work_order(
        work_order_id=work_order_id,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1
