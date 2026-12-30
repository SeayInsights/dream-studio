"""ds work-order command group — parser registration and dispatch.

Split from interfaces/cli/commands/work_order.py (WO-GF-CLI-split).
``register()`` and ``dispatch()`` move here WHOLE and unsplit (no per-group
decomposition needed — the whole `work-order` subparser tree and the
implementation call it routes to are small enough to keep as one shell);
the implementation helpers themselves live grouped by lifecycle/tasks/query
in the three sibling modules.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from pathlib import Path

from core.work_orders.models import (
    DEFAULT_WORK_ORDER_PRIORITY,
    WORK_ORDER_PRIORITIES,
)
from core.work_orders.owner_challenge import ASK_ACTS, CLOSE_REASON_KINDS
from core.work_orders.type_registry import PackManifestError, work_order_type_names

from interfaces.cli.commands.work_order_lifecycle import (
    _work_order_ask_operator,
    _work_order_block,
    _work_order_challenge,
    _work_order_challenge_answer,
    _work_order_close,
    _work_order_delete,
    _work_order_grant_close,
    _work_order_record_prompt_answer,
    _work_order_start,
    _work_order_unblock,
    _work_order_verify_run,
)
from interfaces.cli.commands.work_order_query import (
    _work_order_amend_boundary,
    _work_order_repoint_ac,
    _work_order_carry_over,
    _work_order_carry_repair,
    _work_order_reconcile,
    _work_order_declared_reasons,
    _work_order_add_task,
    _work_order_create,
    _work_order_artifact,
    _work_order_store_artifact,
    _work_order_backfill_artifacts,
    _work_order_executor,
    _work_order_merge_check,
    _work_order_list,
    _work_order_next,
    _work_order_show,
    _work_order_attest,
    _work_order_affirm_impact,
    _work_order_drain_gaps,
    _work_order_verify,
)
from interfaces.cli.commands.work_order_tasks import (
    _work_order_add_dep,
    _work_order_remove_dep,
    _work_order_set_order,
    _work_order_task_done,
    _work_order_tasks,
)

# ---------------------------------------------------------------------------
# Parser registration
# ---------------------------------------------------------------------------


def _declared_type_choices() -> tuple[str, ...] | None:
    """The declared types, for `--type`'s choices; None when the pack manifest cannot be loaded.

    This runs while the parser is BUILT, which is before every command, so a manifest that does
    not load must not make it raise: `ds --help`, `version`, `status`, `doctor` and `project
    list` would all die with a traceback, and `ds doctor` is the command that diagnoses it.

    The failure is deferred, not dropped. With no choices argparse accepts any `--type`, and
    every command that reads a work-order type (create included) asks the registry, which raises
    the same PackManifestError again; ds.py prints it as one line naming the manifest.
    """
    with contextlib.suppress(PackManifestError):
        return work_order_type_names()
    return None


def register(subcommands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Attach the ``work-order`` subparser tree to *subcommands*."""
    work_order = subcommands.add_parser("work-order", help="Manage work orders")
    work_order_sub = work_order.add_subparsers(dest="work_order_command", required=True)

    wo_start = work_order_sub.add_parser("start", help="Start a work order and write context")
    wo_start.add_argument("work_order_id", help="Work order UUID")
    wo_start.add_argument(
        "--checkout",
        default=None,
        help="Bind this work order to a checkout of its registered Git repository",
    )
    wo_bind = work_order_sub.add_parser(
        "bind-checkout", help="Correct an open work order's checkout and recorded commit range"
    )
    wo_bind.add_argument("work_order_id", help="Work order UUID")
    wo_bind.add_argument("--checkout", required=True, help="Git checkout root containing the work")
    wo_bind.add_argument("--base", required=True, help="Full SHA before this work order's changes")
    wo_bind.add_argument(
        "--end", default=None, help="Full SHA at the end of the work (current HEAD)"
    )
    wo_bind.add_argument("--reason", required=True, help="Why the recorded boundary is corrected")
    wo_bind.add_argument(
        "--supersede-review",
        action="store_true",
        help="Archive a passing unpublished review and require a new review of the corrected range",
    )
    wo_start.add_argument(
        "--planning-root",
        default=None,
        help="Override .planning/ directory (default: <cwd>/.planning)",
    )
    wo_start.add_argument(
        "--in-sequence",
        action="store_true",
        default=False,
        dest="in_sequence",
        help="Abort (exit 1) if earlier-sequence WOs in the same milestone are not closed",
    )
    wo_start.add_argument(
        "--accept-structure",
        default=None,
        metavar="REASON",
        dest="accept_structure",
        help=(
            "Record why this work order is correctly sized despite breaking a structural "
            "invariant. Takes a reason, not a flag: the reason is stored on the work order"
        ),
    )

    # WO-WO-LIFECYCLE-SURFACE task 1: the authoring door. Every authoring action was raw
    # SQL by an adapter -- a rule violation on its own, and the reason no structural
    # invariant could be enforced anywhere: there was no single place to enforce one.
    # Measured 2026-08-28: 49 of 128 open work orders carry one task or none.
    wo_create = work_order_sub.add_parser(
        "create", help="Create a work order (the single authoring door)"
    )
    wo_create.add_argument("project_id", help="Project UUID")
    wo_create.add_argument("--milestone", required=True, dest="milestone_id", help="Milestone UUID")
    wo_create.add_argument("--title", required=True, help="Work order title")
    wo_create.add_argument(
        "--description",
        required=True,
        help=(
            "The PROMPT for the tasks under this work order: what is being done and why."
            " Required, because a work order without one breaks the prompt chain in the"
            " middle and the tasks have to re-derive an intent nobody wrote down."
            " Measured 2026-09-21: 446 of 1,038 work orders had none, 78-100%% on projects"
            " outside this repo."
        ),
    )
    wo_create.add_argument(
        "--type",
        dest="work_order_type",
        default="infrastructure",
        # REFUSED AT THE DOOR, not filed as infrastructure. This accepted any string while
        # its help said "one of the declared types"; nothing declared them where it could
        # ask. argparse prints the choices in the refusal, so the operator sees the list.
        choices=_declared_type_choices(),
        help="One of the declared work-order types (selects which standards review it)",
    )
    wo_create.add_argument(
        "--priority",
        default=DEFAULT_WORK_ORDER_PRIORITY,
        # Refused at the door, like --type. The queue sorts on this, so an unrecognised
        # value would not be a label that reads oddly -- it would be a work order that
        # sorts somewhere nobody intended and is picked up in the wrong order.
        choices=WORK_ORDER_PRIORITIES,
        help=(
            "What to pick up first: blocker (main is red, or a blocker-class finding),"
            " defect (a regression or non-blocking finding), normal (planned work,"
            " the default), backlog (parked below planned work)."
        ),
    )
    wo_create.add_argument(
        "--originating-symptom",
        default=None,
        help="For a defect: the SQL/TEST check that reproduces it, re-run at close",
    )
    # REQUIRED, because edit attribution has no fallback that is not a guess. The
    # boundary is read back by core.work_orders.boundary.boundary_globs from a literal
    # "Module boundary:" clause in the description. Nothing required it and nothing
    # composed it, so on the live authority 0 of 25 in-progress work orders carried one
    # -- and with no boundary to match, every source edit in a project was attributed to
    # whichever work order started last, regardless of subject. The operator hit that
    # repeatedly when switching projects and had to bypass enforcement to end a session.
    #
    # A rule that nothing refuses is a suggestion. This one is refused here: the door
    # will not mint a work order whose edits cannot be attributed.
    wo_create.add_argument(
        "--module-boundary",
        required=True,
        dest="module_boundary",
        help=(
            "REQUIRED. Comma-separated paths this work order owns "
            "(e.g. 'core/work_orders, interfaces/cli/commands'). Edit attribution "
            "matches against these; without them every edit in the project is "
            "attributed by recency, which is a guess. create does not check that the "
            "paths exist (a boundary is authored before the files of new work do); "
            "amend-boundary does, against the work order's project."
        ),
    )

    wo_add_task = work_order_sub.add_parser(
        "add-task", help="Add a task to a work order (tasks live in SQLite, never in docs)"
    )
    wo_add_task.add_argument("work_order_id", help="Work order UUID")
    wo_add_task.add_argument("--title", required=True, help="Task title")
    wo_add_task.add_argument("--description", default="", help="What done looks like")
    wo_add_task.add_argument(
        "--acceptance",
        dest="acceptance_criteria",
        default=None,
        help="Executable AC: TEST-CHECK / SQL-CHECK plus what to run",
    )
    wo_add_task.add_argument(
        "--why",
        dest="why",
        default=None,
        help=(
            "Why this task carries no executable criterion (20+ chars). A DECLARATION,"
            " not a flag: some claims cannot be computed, and this records which"
        ),
    )
    wo_add_task.add_argument(
        "--scaffold-test",
        dest="scaffold_test",
        default=None,
        metavar="PATH[::test_name]",
        help=(
            "Test-first filing for code that does not exist yet: write a FAILING test stub"
            " at PATH (relative to the current directory; the test name comes from the title"
            " unless given) and file the task against it as its TEST-CHECK. The task cannot"
            " close until the stub's body is replaced with real assertions. Replaces"
            " --acceptance; removed again if admission refuses the task"
        ),
    )
    wo_add_task.add_argument(
        "--project",
        dest="project_id",
        default=None,
        help="Project UUID -- only needed when the work order is not yet projected",
    )

    wo_declared = work_order_sub.add_parser(
        "declared-reasons",
        help="List tasks filed with no executable criterion, on a declared reason (read-only)",
    )
    wo_declared.add_argument(
        "project_id", nargs="?", default=None, help="Limit to one project (default: all)"
    )
    wo_declared.add_argument(
        "--all", dest="include_done", action="store_true", help="Include finished tasks"
    )

    # WO-WO-LIFECYCLE-SURFACE task 4: status that drifts makes every other count
    # untrustworthy -- including the ones this milestone is measured by.
    wo_reconcile = work_order_sub.add_parser(
        "reconcile",
        help="Show records the authority holds open whose work looks finished",
    )
    wo_reconcile.add_argument(
        "project_id", nargs="?", default=None, help="Limit to one project (default: all)"
    )

    # WO-WO-LIFECYCLE-SURFACE task 3. NOT for "I want to work on something else" --
    # tasks that belong to a work order stay on it and you switch work orders instead.
    # This is for a genuine scope change, where the alternatives were --force (which
    # pollutes the bypass audit with something that is not a bypass) or cancelling the
    # tasks (a lie -- the work still needs doing).
    wo_carry = work_order_sub.add_parser(
        "carry-over",
        help="Move out-of-scope tasks to a new linked work order and record the split",
    )
    wo_carry.add_argument("work_order_id", help="Work order the tasks were authored on")
    wo_carry.add_argument(
        "--task",
        action="append",
        default=[],
        dest="task_ids",
        required=True,
        metavar="TASK_ID",
        help="An open task to carry. Repeat for each one",
    )
    wo_carry.add_argument(
        "--title", required=True, help="Title for the work order that receives them"
    )
    wo_carry.add_argument(
        "--reason",
        required=True,
        help="What changed about the scope, or how this work order was mis-scoped",
    )

    # DEF-11: carries made before the projection fix left their source tasks reading open.
    wo_carry_repair = work_order_sub.add_parser(
        "carry-repair",
        help=(
            "Find (and with --apply, finish) carries left unfinished: a task still open on its "
            "source, or one a work order's carry record does not name"
        ),
    )
    wo_carry_repair.add_argument(
        "project_id", nargs="?", default=None, help="Limit to one project (default: all)"
    )
    wo_carry_repair.add_argument(
        "--apply", action="store_true", help="Write the repairs (default is a dry run)"
    )
    wo_carry_repair.add_argument(
        "--include-unrecorded",
        action="store_true",
        help=(
            "Also finish tasks only the destination's record names (a carry whose record on "
            "the source failed to write or was overwritten): records them on the source, then "
            "marks them moved"
        ),
    )

    # WO 17f20d48: acceptance_criteria is write-once in the projection, so a typo in a
    # check was only fixable with --force — bypassing every other gate to correct one
    # string.
    wo_repoint = work_order_sub.add_parser(
        "repoint-ac",
        help="Correct a task's criterion, title, or description with prior values recorded",
    )
    wo_repoint.add_argument("task_id", help="Task UUID")
    wo_repoint.add_argument(
        "--acceptance", dest="acceptance_criteria", help="The corrected criterion, when changing it"
    )
    wo_repoint.add_argument(
        "--reason", required=True, help="Enough to tell a typo fix from a moved goalpost"
    )
    wo_repoint.add_argument("--title", help="Correct the task title in the same recorded event")
    wo_repoint.add_argument(
        "--description", help="Correct the task description in the same recorded event"
    )

    # A BOUNDARY WAS THE ONE FIELD WITH NO CORRECTION PATH. It is composed into the
    # description at create time, and the admission boundary check judges attribution
    # against it -- so a boundary authored before the work order's shape was known refused
    # tasks that genuinely belonged to it, three times on 2026-09-10. The alternative to
    # this command is a vaguer task description, since attribution only judges paths a
    # description NAMES: an honest refusal traded for a silent misattribution.
    wo_amend_boundary = work_order_sub.add_parser(
        "amend-boundary",
        help="Correct a work order's module boundary, recording the prior value and why",
        description=(
            "Correct a work order's module boundary, recording the prior value and why."
            " Every path must already exist: it is checked against the work order's own"
            " project path (any repository under it, for a container project), and"
            " against the global --source-root only when the project has no registered"
            " path. The result's searched_roots lists where it looked. A boundary cannot"
            " be widened to admit what a gate refused, so a file that does not exist yet"
            " can only be named by its directory, which widens the boundary to everything"
            " in it. `create` does not check paths, so a boundary it accepted can still be"
            " refused here."
        ),
    )
    wo_amend_boundary.add_argument("work_order_id", help="Work order UUID")
    wo_amend_boundary.add_argument(
        "--module-boundary",
        required=True,
        dest="module_boundary",
        help="The corrected comma-separated paths this work order owns",
    )
    wo_amend_boundary.add_argument(
        "--reason",
        required=True,
        help="Enough to tell a correction from a widening (30+ chars)",
    )

    wo_show = work_order_sub.add_parser(
        "show",
        help=(
            "Show one work order whole, in any status: description (and its stored length),"
            " module boundary and amendment history, tasks with acceptance criteria and why,"
            " dependencies in both directions, milestone. A task's full text is also in"
            " `tasks --verbose`"
        ),
    )
    wo_show.add_argument("work_order_id", nargs="?", default=None, help="Work order UUID (full id)")
    wo_show.add_argument(
        "--graph",
        action="store_true",
        help=(
            "Instead of one work order, list each open work order with the work orders it"
            " depends on, the ones it blocks, whether it is blocked, and whether it is in"
            " the ready set"
        ),
    )
    wo_show.add_argument(
        "--project", default=None, dest="project_id", help="With --graph: only this project"
    )
    wo_show.add_argument(
        "--include-closed",
        action="store_true",
        help="With --graph: include closed work orders (left out by default)",
    )

    wo_list = work_order_sub.add_parser("list", help="List work orders")
    wo_list.add_argument("--project", default=None, dest="project_id", help="Filter by project_id")
    wo_list.add_argument("--status", default=None, dest="status_filter", help="Filter by status")

    wo_close = work_order_sub.add_parser("close", help="Close a work order (gate-checked)")
    wo_close.add_argument("work_order_id", help="Work order UUID")
    wo_close.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Bypass gate failures -- not the phase: close needs pushed or ci_issues",
    )
    wo_close.add_argument(
        "--owner-answer",
        dest="owner_answer",
        default=None,
        metavar="CHALLENGE_ID",
        help=(
            "--force needs the owner's answer to a challenge naming exactly the gates it"
            " skips: `ds work-order challenge <id> --force --gates ...`, answered with"
            " `ds work-order challenge-answer`"
        ),
    )
    wo_close.add_argument(
        "--skip-verify",
        action="store_true",
        default=False,
        help=(
            "Skip the default-on independent review for this close"
            " (recorded as a gate.bypassed event — never silent)"
        ),
    )
    wo_close.add_argument(
        "--accept-structure",
        default=None,
        metavar="REASON",
        dest="accept_structure",
        help=(
            "Record why this work order is correctly sized despite breaking a structural "
            "invariant (fewer than 2 tasks, or no sibling in its milestone). Takes a "
            "reason, not a flag — unlike --force it records reasoning about THIS gate "
            "instead of bypassing every gate at once"
        ),
    )
    wo_close.add_argument(
        "--planning-root",
        default=None,
        help="Override .planning/ directory (default: <cwd>/.planning)",
    )
    wo_close.add_argument(
        "--message",
        default=None,
        dest="operator_message",
        help=(
            "Close in the operator's own words, from whatever phase the work order is in,"
            " without convening graders. Needs --reason-kind AND the operator's"
            " authority for this work order: a grant (`ds work-order grant-close`) or"
            " a signed-off challenge passed as --owner-answer. Open tasks stay open;"
            " this does not mark them done, and it is never an independently verified"
            " close. Does not combine with --force or --skip-verify."
        ),
    )
    wo_close.add_argument(
        "--reason-kind",
        dest="reason_kind",
        default=None,
        choices=CLOSE_REASON_KINDS,
        help="--message: why the work order closes without a gate (required with --message)",
    )

    wo_delete = work_order_sub.add_parser(
        "delete",
        help=(
            "Delete a work order from any phase. The row stays with status deleted and"
            " its tasks are deleted with it. They are not marked done."
        ),
    )
    wo_delete.add_argument("work_order_id", help="Work order UUID")
    wo_delete.add_argument(
        "--reason",
        required=True,
        help=(
            "Why this work order should not be here. The reason is the operator speaking."
            " An agent must not supply it."
        ),
    )

    wo_review = work_order_sub.add_parser(
        "review",
        help="Hand the work order to review (status: in_review)",
    )
    wo_review.add_argument("work_order_id", help="Work order UUID")
    wo_review.add_argument("--note", default=None, help="What is being handed over")

    # THE REFUSALS ARE THE PHASE ORDER AND NOTHING ELSE (`transition_refusal`). This text once
    # also promised a refusal while "the review still holds the work order", from review lanes
    # that have since been removed; no such refusal is made. It is `description` as well as
    # `help` because `ds work-order pushed --help` prints only the description: the
    # sentence lived in the parent's listing, truncated at the terminal width.
    # `test_documented_refusals_match_actual_refusals` holds the sentences to the behaviour.
    pushed_text = (
        "Record that the work is on GitHub and waiting for Full CI (status: pushed)."
        " Accepted from in_review; from pushed it is a no-op."
        " Refused from created, in_progress, ci_issues, blocked, closed, cancelled and deleted,"
        " and for a work order that does not exist."
    )
    wo_pushed = work_order_sub.add_parser("pushed", help=pushed_text, description=pushed_text)
    wo_pushed.add_argument("work_order_id", help="Work order UUID")
    wo_pushed.add_argument("--note", default=None, help="The PR or branch it went out on")

    wo_ci_failed = work_order_sub.add_parser(
        "ci-failed",
        help="Record that main went red for this work (status: ci_issues)",
    )
    wo_ci_failed.add_argument("work_order_id", help="Work order UUID")
    wo_ci_failed.add_argument("--note", default=None, help="Which run, and what failed")

    wo_block = work_order_sub.add_parser("block", help="Block a work order with a reason")
    wo_block.add_argument("work_order_id", help="Work order UUID")
    wo_block.add_argument("--reason", required=True, help="Block reason")

    wo_unblock = work_order_sub.add_parser(
        "unblock", help="Unblock a work order (back to the phase it was blocked from)"
    )
    wo_unblock.add_argument("work_order_id", help="Work order UUID")

    wo_task_done = work_order_sub.add_parser(
        "task-done", help="Mark a task complete and update context.md"
    )
    wo_task_done.add_argument("work_order_id", help="Work order UUID")
    wo_task_done.add_argument("task_id", help="Task UUID")

    wo_task_start = work_order_sub.add_parser(
        "task-start",
        help="Mark a task in_progress — the state between created and complete",
    )
    wo_task_start.add_argument("work_order_id", help="Work order UUID")
    wo_task_start.add_argument("task_id", help="Task UUID")
    wo_task_done.add_argument(
        "--planning-root",
        default=None,
        help="Override .planning/ directory (default: <cwd>/.planning)",
    )

    wo_tasks = work_order_sub.add_parser("tasks", help="List tasks for a work order")
    wo_tasks.add_argument("work_order_id", help="Work order UUID")
    wo_tasks.add_argument(
        "--verbose", "-v", action="store_true", help="Include full description for each task"
    )

    wo_set_order = work_order_sub.add_parser(
        "set-order", help="Set sequence_order on a work order (sparse 10/20/30)"
    )
    wo_set_order.add_argument("work_order_id", help="Work order UUID")
    wo_set_order.add_argument("sequence_order", type=int, help="Sequence order (integer, e.g. 10)")

    wo_board_state = work_order_sub.add_parser(
        "board-state", help="Read the project-scoped status and version for a Board edit"
    )
    wo_board_state.add_argument("work_order_id", help="Work order UUID")
    wo_board_state.add_argument("--project", required=True, help="Project UUID")

    wo_board_change = work_order_sub.add_parser(
        "board-change",
        help="Make a project-scoped Board edit with stale-view rejection and readback",
    )
    wo_board_change.add_argument("work_order_id", help="Work order UUID")
    wo_board_change.add_argument(
        "--project", required=True, help="Project UUID from the caller's Board"
    )
    wo_board_change.add_argument(
        "--action",
        required=True,
        choices=["review", "pushed", "block", "unblock", "set_order", "add_dep", "remove_dep"],
    )
    wo_board_change.add_argument("--expected-status", required=True)
    wo_board_change.add_argument("--expected-updated-at", required=True)
    wo_board_change.add_argument(
        "--request-id", required=True, help="Unique id for this write and its readback"
    )
    wo_board_change.add_argument(
        "--caller", required=True, help="Person, agent or external app asking for the edit"
    )
    wo_board_change.add_argument(
        "--value", default="", help="Reason, order or dependency id for the action"
    )

    wo_add_dep = work_order_sub.add_parser(
        "add-dep", help="Add a dependency: work_order_id waits for depends_on_id to close"
    )
    wo_add_dep.add_argument("work_order_id", help="Work order UUID")
    wo_add_dep.add_argument("depends_on_id", help="Dependency target UUID")

    wo_remove_dep = work_order_sub.add_parser("remove-dep", help="Remove a dependency edge")
    wo_remove_dep.add_argument("work_order_id", help="Work order UUID")
    wo_remove_dep.add_argument("depends_on_id", help="Dependency target UUID")

    wo_next = work_order_sub.add_parser(
        "next", help="Show next unblocked work order for a project (ready-set selector)"
    )
    wo_next.add_argument("project_id", help="Project UUID")

    wo_verify = work_order_sub.add_parser(
        "verify",
        help="Run independent fresh-context review; gaps become tasks on this work "
        "order while it is open, or a sibling work order once it is closed",
    )
    wo_verify.add_argument("work_order_id", help="Work order UUID")
    wo_verify.add_argument(
        "--protocol",
        default=None,
        help="Verification protocol name (docs/verification-protocols/<name>.md) to review under",
    )

    wo_verify_run = work_order_sub.add_parser(
        "verify-run",
        help=(
            "Run close (default) or verify as a separate, freshly launched verifier run: its"
            " own run id, recorded as the runner of every check. A work order whose checks"
            " were not run by someone other than its authors cannot close without the"
            " operator's override"
        ),
    )
    wo_verify_run.add_argument("work_order_id", help="Work order UUID")
    wo_verify_run.add_argument(
        "--action", choices=("close", "verify"), default="close", help="What the verifier runs"
    )

    # WO-GAP-FANOUT: the drain's operator surface. Written as "the repeatable
    # replacement for a one-off script" and shipped with no call site -- caught on
    # the push by the reachability gate added in this same milestone. Preview is the
    # default; --apply is the deliberate act.
    wo_drain_gaps = work_order_sub.add_parser(
        "drain-gaps",
        help="Collapse open duplicate gap spawns of one category down to the earliest. "
        "Previews by default; --apply to cancel.",
    )
    wo_drain_gaps.add_argument("project_id", help="Project UUID")
    wo_drain_gaps.add_argument(
        "--apply",
        action="store_true",
        help="Actually cancel the duplicates (default is preview, which changes nothing)",
    )

    wo_attest = work_order_sub.add_parser(
        "attest",
        help="Operator-attest a WO complete (recorded review verdict) when done work has no "
        "machine-traceable evidence — auditable, not force",
    )
    wo_attest.add_argument("work_order_id", help="Work order UUID")
    wo_attest.add_argument(
        "--reason", required=True, help="Why the work is done (persisted as the attestation)"
    )
    wo_attest.add_argument(
        "--owner-answer",
        dest="owner_answer",
        default=None,
        metavar="CHALLENGE_ID",
        help=(
            "Attesting needs the owner's answer to a challenge naming exactly this reason:"
            " `ds work-order challenge <id> --attest --reason ...`, answered with"
            " `ds work-order challenge-answer`"
        ),
    )

    wo_challenge = work_order_sub.add_parser(
        "challenge",
        help=(
            "Write an owner challenge (15 minutes at most) for `close --force` or `attest`;"
            " the owner answers it with challenge-answer. Stops an agent that skips the"
            " instruction; not a security boundary"
        ),
    )
    wo_challenge.add_argument("work_order_id", help="Work order UUID")
    wo_kind = wo_challenge.add_mutually_exclusive_group(required=True)
    wo_kind.add_argument("--force", action="store_true", help="Challenge a forced close")
    wo_kind.add_argument("--attest", action="store_true", help="Challenge an attestation")
    wo_kind.add_argument(
        "--message-close",
        dest="message_close",
        action="store_true",
        help="Challenge a close in words: the operator signs off why (--reason-kind, --reason)",
    )
    wo_challenge.add_argument(
        "--reason-kind",
        dest="reason_kind",
        default=None,
        choices=CLOSE_REASON_KINDS,
        help="--message-close: the reason kind",
    )
    wo_challenge.add_argument(
        "--gates", default=None, help="--force: the exact gates to be skipped, comma-separated"
    )
    wo_challenge.add_argument(
        "--reason", default=None, help="--attest: the exact reason; --message-close: the message"
    )

    wo_ask = work_order_sub.add_parser(
        "ask-operator",
        help=(
            "AGENT: raise an ask for the operator's confirmation (15 minutes at most) and print"
            " the exact words to say to them. A reply in the chat confirms nothing; the operator"
            " confirms with challenge-answer at a real terminal"
        ),
    )
    wo_ask.add_argument("work_order_id", help="Work order UUID")
    wo_ask.add_argument("--act", required=True, choices=sorted(ASK_ACTS))
    wo_ask.add_argument(
        "--reason-kind",
        dest="reason_kind",
        default=None,
        choices=CLOSE_REASON_KINDS,
        help="grant-close, message-close: the reason kind",
    )
    wo_ask.add_argument(
        "--reason", default=None, help="grant-close, message-close: the exact words"
    )
    wo_ask.add_argument(
        "--gates", default=None, help="force-close: the exact gates to be skipped, comma-separated"
    )

    work_order_sub.add_parser(
        "record-prompt-answer",
        help=(
            "HOOK: record the operator's pick in an AskUserQuestion prompt as the confirmation of"
            " one ask. Reads a PostToolUse hook payload on stdin; run by the operator's hook"
            " (docs/CLI.md), not by an agent"
        ),
    )

    wo_grant = work_order_sub.add_parser(
        "grant-close",
        help=(
            "OPERATOR: permit one message close of this work order for one reason kind."
            " Asks for confirmation at a real terminal; an agent cannot run it"
        ),
    )
    wo_grant.add_argument("work_order_id", help="Work order UUID")
    wo_grant.add_argument(
        "--reason-kind", dest="reason_kind", required=True, choices=CLOSE_REASON_KINDS
    )
    wo_grant.add_argument("--reason", required=True, help="The operator's words (kept on record)")

    wo_answer = work_order_sub.add_parser(
        "challenge-answer",
        help="OWNER: show a challenge and confirm it at a real terminal",
    )
    wo_answer.add_argument("work_order_id", help="Work order UUID")
    wo_answer.add_argument("challenge_id", help="The id `challenge` printed")

    wo_affirm = work_order_sub.add_parser(
        "affirm-impact",
        help="Record a change-impact affirmation (auth/contract/migration/changelog) — "
        "satisfies the change_impact_affirmed close gate",
    )
    wo_affirm.add_argument("work_order_id", help="Work order UUID")
    wo_affirm.add_argument(
        "--auth", action="store_true", help="Change touches auth / session / token handling"
    )
    wo_affirm.add_argument(
        "--contract", action="store_true", help="Change alters an API / route / schema contract"
    )
    wo_affirm.add_argument(
        "--migration", action="store_true", help="Change touches a migration / DDL site"
    )
    wo_affirm.add_argument("--changelog", action="store_true", help="Change is changelog-worthy")
    wo_affirm.add_argument("--note", default="", help="Optional context for the affirmation")

    # WO-MERGE-BEFORE-VERIFY: the operator-reachable surface. Its own verify found
    # the checker had NO production call site — "a gate that exists, is correct, and
    # sits where it cannot stop the thing it was built to stop", which is the very
    # diagnosis the work order was registered on. A checker nobody can invoke is
    # not a check.
    wo_merge_check = work_order_sub.add_parser(
        "merge-check",
        help="Is this change's work order verdict green? Reports before a merge; "
        "never blocks. Use --override to record a deliberate merge past a red one.",
    )
    wo_merge_check.add_argument(
        "work_order_id", nargs="?", default=None, help="Work order UUID (or use --branch)"
    )
    wo_merge_check.add_argument(
        "--branch", default=None, help="Resolve the work order from a branch name"
    )
    wo_merge_check.add_argument(
        "--override",
        default=None,
        metavar="REASON",
        help="Record a deliberate merge past a non-green verdict, with this reason "
        "(emits a gate.bypassed event — the count surfaces in ds doctor)",
    )
    wo_merge_check.add_argument(
        "--pr", type=int, default=None, help="PR number, recorded with an override"
    )

    wo_executor = work_order_sub.add_parser(
        "executor", help="Resolve which model should execute this WO (escalation-aware)"
    )
    wo_executor.add_argument("work_order_id", help="Work order UUID")

    wo_artifact = work_order_sub.add_parser(
        "artifact", help="Print a stored WO artifact from the authority (no disk read)"
    )
    wo_artifact.add_argument("work_order_id", help="Work order UUID")
    wo_artifact.add_argument("kind", help="Artifact kind (e.g. api_contract, review_verdict, eval)")
    wo_artifact.add_argument(
        "--instance",
        dest="instance_key",
        default="",
        help="instance_key for multi-instance kinds (e.g. the eval_type); default '' (singleton)",
    )

    wo_store = work_order_sub.add_parser(
        "store-artifact",
        help=(
            "Store a security_scan (measured by running the scanner) or an api_contract"
            " (operator text; --ratify to ratify) with real provenance"
        ),
    )
    wo_store.add_argument("work_order_id", help="Work order UUID")
    wo_store.add_argument("kind", choices=["security_scan", "api_contract"])
    wo_store.add_argument(
        "--from-file", dest="from_file", default=None, help="api_contract: the contract text"
    )
    wo_store.add_argument(
        "--ratify",
        action="store_true",
        help="api_contract: ratify it. Asks the owner to type RATIFY at a terminal",
    )
    wo_store.add_argument(
        "--ratified-by", dest="ratified_by", default=None, help="Who ratifies (default: you)"
    )
    wo_store.add_argument(
        "--base",
        dest="base_ref",
        default=None,
        help="security_scan: diff base for the scan (default: origin/main)",
    )

    wo_backfill = work_order_sub.add_parser(
        "backfill-artifacts",
        help="Copy .planning ceremony artifacts into the authority (idempotent upsert)",
    )
    wo_backfill.add_argument(
        "--planning-root",
        dest="planning_root",
        default=None,
        help="Planning root to read from; defaults to <source_root>/.planning",
    )
    wo_backfill.add_argument(
        "--dry-run",
        action="store_true",
        help="Count what would be written without writing it",
    )


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def dispatch(
    args: argparse.Namespace,
    *,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    if args.work_order_command == "start":
        planning_root = Path(args.planning_root).resolve() if args.planning_root else None
        return _work_order_start(
            work_order_id=args.work_order_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            planning_root=planning_root,
            in_sequence=getattr(args, "in_sequence", False),
            accept_structure=getattr(args, "accept_structure", None),
            checkout_root=Path(args.checkout) if args.checkout else None,
        )
    if args.work_order_command == "bind-checkout":
        from interfaces.cli.commands.work_order_lifecycle import _work_order_bind_checkout

        return _work_order_bind_checkout(
            work_order_id=args.work_order_id,
            checkout=Path(args.checkout),
            base_commit=args.base,
            end_commit=args.end,
            reason=args.reason,
            supersede_review=args.supersede_review,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "create":
        return _work_order_create(
            project_id=args.project_id,
            milestone_id=args.milestone_id,
            title=args.title,
            description=args.description,
            work_order_type=args.work_order_type,
            priority=args.priority,
            originating_symptom=args.originating_symptom,
            module_boundary=args.module_boundary,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "add-task":
        return _work_order_add_task(
            work_order_id=args.work_order_id,
            title=args.title,
            description=args.description,
            acceptance_criteria=args.acceptance_criteria,
            why=args.why,
            scaffold_test=args.scaffold_test,
            project_id=args.project_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "declared-reasons":
        return _work_order_declared_reasons(
            project_id=args.project_id,
            include_done=args.include_done,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "reconcile":
        return _work_order_reconcile(
            project_id=args.project_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "carry-over":
        return _work_order_carry_over(
            work_order_id=args.work_order_id,
            task_ids=args.task_ids,
            title=args.title,
            reason=args.reason,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "carry-repair":
        return _work_order_carry_repair(
            project_id=args.project_id,
            apply=args.apply,
            include_unrecorded=args.include_unrecorded,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "repoint-ac":
        return _work_order_repoint_ac(
            task_id=args.task_id,
            acceptance_criteria=args.acceptance_criteria,
            reason=args.reason,
            title=args.title,
            description=args.description,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "amend-boundary":
        return _work_order_amend_boundary(
            work_order_id=args.work_order_id,
            module_boundary=args.module_boundary,
            reason=args.reason,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "show":
        return _work_order_show(
            work_order_id=args.work_order_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            graph=args.graph,
            project_id=args.project_id,
            include_closed=args.include_closed,
        )
    if args.work_order_command == "list":
        return _work_order_list(
            project_id=args.project_id,
            status_filter=args.status_filter,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "close":
        planning_root = Path(args.planning_root).resolve() if args.planning_root else None
        return _work_order_close(
            work_order_id=args.work_order_id,
            force=args.force,
            skip_verify=args.skip_verify,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            planning_root=planning_root,
            accept_structure=getattr(args, "accept_structure", None),
            operator_message=getattr(args, "operator_message", None),
            owner_answer=args.owner_answer,
            reason_kind=getattr(args, "reason_kind", None),
        )
    if args.work_order_command == "challenge":
        return _work_order_challenge(
            work_order_id=args.work_order_id,
            act="force" if args.force else "message_close" if args.message_close else "attest",
            gates=args.gates,
            reason=args.reason,
            reason_kind=args.reason_kind,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "ask-operator":
        return _work_order_ask_operator(
            work_order_id=args.work_order_id,
            act=args.act,
            gates=args.gates,
            reason=args.reason,
            reason_kind=args.reason_kind,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "record-prompt-answer":
        return _work_order_record_prompt_answer(
            source_root=source_root, dream_studio_home=dream_studio_home
        )
    if args.work_order_command == "grant-close":
        return _work_order_grant_close(
            work_order_id=args.work_order_id,
            reason_kind=args.reason_kind,
            reason=args.reason,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "challenge-answer":
        return _work_order_challenge_answer(
            work_order_id=args.work_order_id,
            challenge_id=args.challenge_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "delete":
        return _work_order_delete(
            work_order_id=args.work_order_id,
            reason=args.reason,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command in ("review", "pushed", "ci-failed"):
        from core.work_orders.mutations import advance_work_order

        import json as _json

        _advanced = advance_work_order(
            work_order_id=args.work_order_id,
            # The command name is the destination, with one spelling difference:
            # `ci-failed` reads as an event and `ci_issues` is the status it lands on.
            to={"review": "in_review", "pushed": "pushed", "ci-failed": "ci_issues"}[
                args.work_order_command
            ],
            note=args.note,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
        print(_json.dumps(_advanced, indent=2))
        return 0 if _advanced.get("ok") else 1

    if args.work_order_command == "block":
        return _work_order_block(
            work_order_id=args.work_order_id,
            reason=args.reason,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "unblock":
        return _work_order_unblock(
            work_order_id=args.work_order_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "task-start":
        import json as _json

        from core.work_orders.mutations import start_task

        _result = start_task(
            work_order_id=args.work_order_id,
            task_id=args.task_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
        print(_json.dumps(_result, indent=2))
        return 0 if _result.get("ok") else 1

    if args.work_order_command == "task-done":
        planning_root = Path(args.planning_root).resolve() if args.planning_root else None
        return _work_order_task_done(
            work_order_id=args.work_order_id,
            task_id=args.task_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            planning_root=planning_root,
        )
    if args.work_order_command == "tasks":
        return _work_order_tasks(
            work_order_id=args.work_order_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            verbose=getattr(args, "verbose", False),
        )
    if args.work_order_command == "set-order":
        return _work_order_set_order(
            work_order_id=args.work_order_id,
            sequence_order=args.sequence_order,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "board-change":
        from core.work_orders.board_changes import board_change

        result = board_change(
            project_id=args.project,
            work_order_id=args.work_order_id,
            action=args.action,
            expected_status=args.expected_status,
            expected_updated_at=args.expected_updated_at,
            request_id=args.request_id,
            caller=args.caller,
            value=args.value,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
        print(json.dumps(result, indent=2))
        return 0 if result.get("ok") else 1
    if args.work_order_command == "board-state":
        from core.work_orders.board_changes import board_state

        result = board_state(
            project_id=args.project,
            work_order_id=args.work_order_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
        print(json.dumps(result, indent=2))
        return 0 if result.get("ok") else 1
    if args.work_order_command == "add-dep":
        return _work_order_add_dep(
            work_order_id=args.work_order_id,
            depends_on_id=args.depends_on_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "remove-dep":
        return _work_order_remove_dep(
            work_order_id=args.work_order_id,
            depends_on_id=args.depends_on_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "next":
        return _work_order_next(
            project_id=args.project_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "verify":
        return _work_order_verify(
            work_order_id=args.work_order_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            protocol=args.protocol,
        )
    if args.work_order_command == "verify-run":
        return _work_order_verify_run(
            work_order_id=args.work_order_id,
            action=args.action,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "drain-gaps":
        return _work_order_drain_gaps(
            project_id=args.project_id,
            apply=args.apply,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "attest":
        return _work_order_attest(
            work_order_id=args.work_order_id,
            reason=args.reason,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            owner_answer=args.owner_answer,
        )
    if args.work_order_command == "store-artifact":
        return _work_order_store_artifact(
            work_order_id=args.work_order_id,
            kind=args.kind,
            from_file=args.from_file,
            ratify=args.ratify,
            ratified_by=args.ratified_by,
            base_ref=args.base_ref,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "affirm-impact":
        _touched = [
            c for c in ("auth", "contract", "migration", "changelog") if getattr(args, c, False)
        ]
        return _work_order_affirm_impact(
            work_order_id=args.work_order_id,
            touched=_touched,
            note=args.note,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "merge-check":
        return _work_order_merge_check(
            work_order_id=args.work_order_id,
            branch=args.branch,
            override=args.override,
            pull_request=args.pr,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "executor":
        return _work_order_executor(
            work_order_id=args.work_order_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "artifact":
        return _work_order_artifact(
            work_order_id=args.work_order_id,
            kind=args.kind,
            instance_key=getattr(args, "instance_key", ""),
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.work_order_command == "backfill-artifacts":
        return _work_order_backfill_artifacts(
            planning_root=args.planning_root,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            dry_run=args.dry_run,
        )
    print(f"Unknown work-order command: {args.work_order_command}", file=sys.stderr)
    return 1
