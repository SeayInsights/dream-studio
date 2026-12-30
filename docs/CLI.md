# Dream Studio CLI Reference

The `ds` command is the operator surface over the SQLite authority. Every command reads or
mutates authority state and prints the returned record. This reference is moved out of the
README so the README can stay focused on what the substrate guarantees; it is the complete
command surface.

## Project
| Command | Description |
|---------|-------------|
| `ds project register --name "Name" --path <dir>` | Register a new project and write marker |
| `ds project list` | List registered projects |
| `ds project set-active <id>` | Set the active project |
| `ds project status <id>` | Show milestone and work-order summary |
| `ds project next <id>` | Return the next open work order |
| `ds project deactivate <id>` | Deactivate a project |

## Work Order
| Command | Description |
|---------|-------------|
| `ds work-order start <id>` | Start a work order and write context.md |
| `ds work-order start <id> --checkout <path>` | Start against a specified checkout of the registered Git repository |
| `ds work-order bind-checkout <id> --checkout <path> --base <sha> [--end <sha>] --reason "..."` | Correct a created, in-progress, or blocked work order's checkout and range; extend a reviewed end after CI failure within the same checkout |
| `ds work-order list` | List work orders |
| `ds work-order show --graph [--project <id>] [--include-closed]` | Show every open work order with what it depends on, what it blocks, whether it is blocked and whether it is in the ready set |
| `ds work-order show <id>` | Show one work order whole in any status: description and its stored length, module boundary and amendment history, tasks with acceptance criteria and why, dependencies in both directions, milestone |
| `ds work-order close <id>` | Close a work order (gate-checked). `--force` needs `--owner-answer <challenge id>`, an owner-answered challenge naming exactly the gates it skips (always including `executable_ac`, which a forced close does not evaluate). A passing `TEST-CHECK` or `SQL-CHECK` only satisfies the close when it was run by a launched run that is not an author of the work order (see `verify-run`); a close from a shell no run launched is refused naming the unknown side |
| `ds work-order close <id> --message "..." --reason-kind <kind>` | Close in the operator's words, with no check, review or verifier, from whatever phase the work order is in. Refused unless `--reason-kind` is one of `duplicate`, `already-concluded`, `superseded-by-operator-decision` AND the operator has authorised it for this work order and kind, either with a grant (`ds work-order grant-close`, below) or by signing off this exact message (`ds work-order challenge <id> --message-close --reason-kind <kind> --reason "<the message>"`, answered with `challenge-answer`, then passed as `--owner-answer <challenge id>`). The refusal prints both commands. The close event records `reason_kind`, the `grant_id` or the `signoff`, and `closed_by_run` (the run id, or `unknown`), and says `independently_verified: false`: a message close is never an independently verified close. Open tasks stay open. A work order whose work is done but unverified is not closed this way; it is closed by `verify-run` |
| `ds work-order grant-close <id> --reason-kind <kind> --reason "<operator words>"` | OPERATOR ONLY: permit one message close of this work order for this reason kind. It shows what is being permitted and needs the work order id typed back at a real terminal; no terminal, nothing granted, so an agent's shell cannot run it. The grant records who gave it and the operator's words, is for that work order and kind only, and is spent by the close it authorises. `close` has no argument that carries a grant: it looks one up in the authority. Legacy work orders (events written before the author stamp) are not special-cased: they need a grant or a sign-off to be message-closed, and `verify-run` cannot close them because their author is unknown. A program running as the same user can supply a terminal or write the row: this stops an agent that skips the instruction, it is not a security boundary |
| `ds work-order verify-run <id> [--action close\|verify]` | Run `close` (default) or `verify` as a separate, freshly launched verifier run with its own run id (a child of the launching run, if any), recorded as the runner of every check. Tests are run by a different agent than the one that authored them: a passing `TEST-CHECK` or `SQL-CHECK` (both are text the work order's author wrote) run by an author of the work order, by a descendant of one, by no launched run at all, or against an author nobody recorded, does not satisfy `executable_ac`, `all_tests_pass` or `verify`. Authors are the runs that started or completed the work order's tasks (`trace.author_run`; `unknown` when no launched run made the write). It takes no `--force`, `--message`, `--skip-verify` or `--owner-answer`; the operator's overrides stay on `close`. What it does NOT stop: the run id is the `DS_RUN_ID` environment variable, so a same-user process that clears or forges it (`unset DS_RUN_ID`, then `verify-run`) gets a fresh run id that looks independent; this is the same limit as the owner challenge, it stops an agent that skips the instruction and is not a security boundary. A task changed through the MCP server is stamped with the server process's run id, not the client's (the client name is in `trace.mcp_client`), and `ds ci` auto-close runs outside any run, so it is refused for a work order with a `TEST-CHECK` or `SQL-CHECK`: the operator closes those with `ds work-order verify-run <id>` (when the work was done in launched runs) or `close --force` with the owner's answer. The Rust port (`ds-rs`) neither stamps nor compares: it declines a close of such a work order and any write inside a launched run, and the Python `ds` does it |
| `ds work-order challenge <id> --force --gates a,b` / `--attest --reason "..."` / `--message-close --reason-kind <kind> --reason "<message>"` | Write an owner challenge naming the exact gates to skip, the exact attestation reason, or the reason kind and exact message the operator signs off for a message close, with a random nonce and an expiry of at most 15 minutes. A refused `close --force` prints the gates and this command |
| `ds work-order challenge-answer <id> <challenge id>` | The OWNER runs this from a real terminal: it shows the challenge text (with its nonce) and asks for the challenge id to be typed. The answer records who gave it and `answered_via: terminal` (a label, see `ask-operator`); an answer for a `grant-close` ask also records the grant it asked for, in the same transaction, once. No terminal, nothing answered. An answer works once, for that work order and that gate list or reason only, and the act's record (the `gate.bypassed` events, the close result, the attestation verdict) names it. A challenge that cannot be written or read is a refusal. A program running as the same user can supply a terminal: this stops an agent that skips the instruction, it is not a security boundary |
| `ds work-order ask-operator <id> --act grant-close\|force-close\|message-close [--reason-kind <kind> --reason "<words>"] [--gates a,b]` | AGENT: raise an ask for the operator's confirmation from a chat session. It writes a pending record (the owner challenge, plus `grant-close`, whose confirmation records a close grant for that kind and those words) naming the exact act, work order, reason kind and words or gates, with a random nonce and an expiry of at most 15 minutes, and prints `say_to_operator`: the text the agent says to the operator verbatim. That text shows the one thing they are asked to confirm and the one command that confirms it, `ds work-order challenge-answer <id> <challenge id>`, which the operator runs at a real terminal, and says that a reply in the chat does not confirm it. The agent then stops; it passes `--owner-answer <challenge id>` to `close --force` or `close --message` after the operator has run the command (a `grant-close` ask needs no argument: the confirmation records the grant and `close --message` finds it). A confirmation is for that one ask only (work order, act, kind, exact words or gates, nonce): it is spent by the act it authorises, expires, and is refused for another work order, kind, words or gate list, after an expiry, or a second time. **What a confirmation proves, and what it does not.** There are two carriers, recorded as `answered_via` on the ask and repeated as `signed_off_via`, `granted_via` or `owner_answer_via` on the close event, the grant, the `gate.bypassed` event and the attestation: `terminal` (a typed confirmation at a real terminal, `challenge-answer`) and `harness-prompt` (the operator's pick in Claude Code's own question prompt, `record-prompt-answer` below). Both values are recorded LABELS, not proof. A program running as the same user can supply a terminal (a Windows ConPTY does), can call `owner_challenge.answer(..., via="terminal")` directly, or can write the authority row; and it can pipe a hand-written payload into `record-prompt-answer`. The nonce does not help, because the ask prints it. This stops an agent that skips the instruction; it is not a security boundary. A message in the chat is not a carrier: "the operator said yes" is text the agent can write, and nothing accepts it. The ask also prints `harness_prompt`, the one `AskUserQuestion` the agent may put to the operator instead: the exact question (the act, work order, kind and words, challenge id, nonce and expiry on one line, after `DREAM STUDIO CONFIRMATION.`) and exactly two options, `Confirm <act> for <work order>` and `Do not`. A `grant-close` ask is answered and its grant written in one transaction: a failure leaves the ask unanswered and answerable again. A grant, from an ask or from `grant-close`, expires 24 hours after it is given (the expiry is on the grant and `close --message` refuses it afterwards, naming the expiry); a grant recorded before expiry existed has none and is refused, so the operator grants again. The Rust port does not route it |
| `ds work-order record-prompt-answer` | HOOK: record the operator's pick in an `AskUserQuestion` prompt as the confirmation of one ask. It reads a Claude Code `PostToolUse` hook payload (at most 1 MiB) on stdin and takes no argument, so there is nothing for an agent to type. The operator installs the hook once, in their user settings (`~/.claude/settings.json`), because Dream Studio no longer projects any Claude Code hook: `{"hooks": {"PostToolUse": [{"matcher": "AskUserQuestion", "hooks": [{"type": "command", "command": "ds work-order record-prompt-answer"}]}]}}`. A question that does not begin `DREAM STUDIO CONFIRMATION` is some other question: it is acknowledged (exit 0) and nothing is recorded. One that does is recorded only when ALL of this holds, and otherwise refused with the reason on stderr and **exit 2** (Claude Code shows a `PostToolUse` hook's stderr to the agent only on exit 2; on exit 0 it shows nothing and another non-zero code gives only a "hook failed" notice): the payload is `PostToolUse` for the tool `AskUserQuestion` exactly; one question, with the harness' `tool_response.answers` agreeing with `tool_input.answers`; the question equals, word for word, the question of one pending, unexpired, unspent ask; the header, `multiSelect: false` and both options (label and description) are exactly the ask's `harness_prompt`; the selection is the confirm option (any other text is refused); and no `PreToolUse` or `PermissionRequest` hook whose matcher could match `AskUserQuestion` is configured in the user, project, project-local or managed settings files `ds` can read (the project directory is `CLAUDE_PROJECT_DIR`, which Claude Code sets for hooks, and the payload's `cwd` when it is a string; with neither, the project's files cannot be cleared and it refuses; an unreadable file refuses). What it records is a LABEL: `answered_via: harness-prompt` with `answered_evidence` (the session id and tool call id the payload claims, the question, the selection, the permission mode, the settings files checked). `Do not` marks the ask `declined` and exits 0; a decline cannot flip an ask that is answered, used or expired. A decline binds only if the hook ran: with the hook missing, nothing records it and the ask stays pending until it expires, so a "no" in the prompt is not a veto. **The outcome is checked when the confirmation is spent, not when it is recorded.** A hand-written payload is text any same-user shell can write (an unchecked payload opened every operator-only act in review), and the transcript line for a tool result is not written yet when the `PostToolUse` hook runs (measured). So a close grant, `close --message` and `close --force` that rest on a `harness-prompt` confirmation re-check Claude Code's own transcript, `<claude config root>/projects/<project>/<session id>.jsonl` (the config root is `CLAUDE_CONFIG_DIR` or `~/.claude`; the file is found from the session id and never from a path in the payload; exactly one must exist), and refuse, naming why, unless it holds the model's `AskUserQuestion` call with the ask's exact question and options and its one tool result with `permissionDecision: {decision: accept, source: user_temporary}` and the confirm option as the answer. Measured on Claude Code 2.1.331 and in the operator's own interactive transcripts (70+ results): a person answering writes `user_temporary` (with `grantScope: once`); a `PreToolUse` hook answering writes `source: hook`. That catches every hook-answered case whatever installed the hook (a plugin, `--settings`, skill frontmatter, a hook that removes itself). **What it proves:** Claude Code recorded a permission decision made by a person (or a host acting for one) for that exact question. **What it does not:** an agent that can append a line to the transcript file as the same user can forge one; an SDK `canUseTool` host answering is recorded as `user_temporary` too (my own SDK-driven run produced it); a session run without a transcript (`--no-session-persistence`, `CLAUDE_CODE_SKIP_PROMPT_HISTORY`) or whose transcript was swept (`cleanupPeriodDays`) confirms nothing; the line can be a moment behind, so a refusal that says so is retried. It is a recorded label plus a cross-check, not a security boundary, and the command, `ask-operator` and each record say so. The settings-file scan reads files only: the Windows registry policy (`HKCU\SOFTWARE\Policies\ClaudeCode` `Settings`) and HKLM MDM sources are not read (the transcript check covers a hook from either). Nothing in the `PermissionRequest` or `PostToolUse` payload for a `Bash` call says whether a person approved it rather than a settings allow rule, a permission mode or a hook (measured: identical apart from `permission_mode`), so no confirmation is built on approving a command. The Rust port does not route it |
| `ds work-order task-done <wo_id> <task_id>` | Mark a task complete |
| `ds work-order tasks <id>` | List tasks for a work order |
| `ds work-order block <id> --reason "..."` | Block a work order |
| `ds work-order unblock <id>` | Unblock a work order |
| `ds work-order affirm-impact <id> [--auth\|--contract\|--migration\|--changelog\|--note]` | Record the change-impact affirmation the close gate requires |
| `ds work-order store-artifact <id> security_scan [--base REF]` | Run the diff-scoped security scanner in the work order's repository and store the result (a finding is a `BLOCKED:` line that blocks close) inside a provenance envelope naming this command and the repository's HEAD. The content is measured, never supplied |
| `ds work-order store-artifact <id> api_contract --from-file F [--ratify [--ratified-by NAME]]` | Store the operator's contract text with the same provenance. A contract that already says `Status: Ratified` is refused; `--ratify` sets it and records who, and asks the owner to type `RATIFY` at a terminal (no terminal, nothing stored). A tripwire for an agent that skips the instruction, not a security boundary |

When `start` runs from a linked checkout of the registered repository, Studio records that
checkout automatically. Use `--checkout` to select it explicitly from another directory.
For a work order started before this behavior, `bind-checkout` requires the full base SHA
before its changes. Supply the current checkout HEAD as `--end` when tasks are complete.
An order already in review must be blocked before correction, then sent to review again.
The correction retains the previous boundary and its reason. A separate marker records that
the work order is bound, so a missing or corrupt boundary cannot silently restore the
registered checkout. A missing checkout or a checkout whose HEAD leaves the recorded base
also blocks verification and close until the binding is repaired.
A failed review verdict can be followed by a checkout correction: Studio archives that
failed verdict and keeps it blocking until a fresh review replaces it. A passing verdict
can be superseded only when the work order is in `ci_issues`, the checkout and base are
unchanged, and the new end descends from the reviewed end. If the recorded end is not
even a descendant of its own base, Studio permits a same-checkout correction in
`ci_issues` after a prior verdict; a valid divergent end remains blocked. Studio
archives the prior verdict and records a failing placeholder so a fresh review is
required. An unreadable
verdict cannot be rebound. If commits were already attributed to the old
checkout, Studio archives that list and records the commits in the corrected range.

## Milestone
| Command | Description |
|---------|-------------|
| `ds milestone list <project_id>` | List milestones for a project |
| `ds milestone close <id>` | Close a milestone |
| `ds milestone status <id>` | Show milestone detail and open gate checks |

## Design Brief
| Command | Description |
|---------|-------------|
| `ds design-brief show <project_id>` | Show project design brief |
| `ds design-brief create <project_id>` | Create a draft design brief |
| `ds design-brief lock <brief_id>` | Lock a design brief (human approval gate) |
| `ds design-brief update <id> --field X --value Y` | Update a field |

## Spool
| Command | Description |
|---------|-------------|
| `ds spool ingest` | Ingest pending spool events into SQLite |
| `ds spool archive` | Archive processed spool events |

## Verification
| Command | Description |
|---------|-------------|
| `ds prove` | Run the two-claim substrate demonstration against a disposable scratch project (CI-usable; non-zero exit on any failure). `--json` for machine output. |
| `ds grader profiles` | Print which provider will grade each verify role (role → provider) and how to change it |
| `ds grader probe` | Ask each role's provider one trivial question; exits 1 and names the cause (not installed, no answer, exited, empty) if one does not answer. `ds work-order verify` runs the same probe first and refuses to start a long review against a dead provider; `DS_GRADER_PROBE=off` skips it, `DS_GRADER_PROBE_TIMEOUT` sets the wait (default 45s) |

## Health checks
| Command | Plane | Description |
|---------|-------|-------------|
| `ds validate` | DB authority | Schema version, migrations, module profiles |
| `ds doctor` | Installed runtime | Installed app, authority, retired Studio hooks, version; `--fix` retires leftover Studio hooks (the dispatcher group and the `-m emitters.claude_code.run` groups an older installer wrote), requeues failed spool events and updates the version marker |
| `ds version` | — | Show Dream Studio version |
| `ds status` | — | Show installed runtime status |

No hook reads a session transcript at `Stop` any more: the module that did
(`emitters.claude_code.run`) is deleted, and `ds doctor --fix` retires the settings groups that
still run it, which otherwise print `No module named emitters.claude_code.run` on every event. A
turn's token counts reach the authority only through `ds usage record`, which writes the
`token.consumed` event.
