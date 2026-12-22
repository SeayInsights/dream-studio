# Studio-managed verified runs: threat and control boundary

Status: draft, written 2026-12-20 for work order 06e78dfc (milestone 2492d68c).

For each class of action a provider can take: can Dream Studio observe it, can it control it, and what holds the line
when it can do neither. "Observed" means the wrapper sees the action as an event or a request. "Controlled" means the
wrapper can stop it before it happens. The last column names the control that does not depend on either.

This document does not claim complete tool-action capture, and neither does any output of the engine. A check of the
final artifact tells Dream Studio what the result is; it does not tell it what the provider did to get there.

## Who is the adversary

The provider process and the model inside it. It is not assumed to be malicious. It is assumed to be wrong sometimes,
to claim work it did not do, and to take any path that the environment allows, including promoting its own change or
editing the settings that govern it.

## Action classes

| Action | Claude Code | Codex | What holds the line when it is neither seen nor stopped |
|---|---|---|---|
| Write a file inside the workspace | Seen when the tool asks permission or reports its result; not seen when an allow rule or mode lets it run unasked. | Seen when it asks (`item/fileChange/requestApproval`) and in `item/started`; a write Codex does not ask about is not seen. | The final diff against the recorded base. A write the stream did not show is still in the diff, and the output says the action list is incomplete. |
| Write a file outside the workspace | Not contained by Dream Studio. The CLI's own sandbox was not examined. | Not contained on the measured Windows machine: no Codex sandbox ran a shell there. | Nothing, in the first slice. Reported as an uncontained action class in every verdict. |
| Run a shell command | The command line is seen when permission is asked and in the tool result. | Seen when asked; a command Codex judges safe runs unasked. | The command's effects inside the workspace appear in the diff. Its effects elsewhere are uncontained. |
| Processes, network calls and files a command touches | Not seen. | Not seen. | Uncontained. The provider needs network to reach its own API, so `--network none` cannot be applied to it. |
| Git operations in the workspace, including moving refs | Seen as commands. | Seen as commands. | The run's own clone has no remote or configured path to the target, and the mediated tools may not read or write its `.git` (so no hook or config can be planted), so moving a ref there changes nothing in the target. Code a check runs is not held by this: it runs as the owner and can name the target by path. |
| Promote its own change to the target branch | Possible only through a path to the target repository. | Same. | Isolation (no remote or configured path to the target) and promotion control (Dream Studio's `promote` is the only code of Studio's that writes the target ref, and only from a verdict for the same tree that descends from the recorded base). Not held against code a check runs as the owner (see the next section). |
| Answer its own approval | Hook outputs can allow or deny; a host answers `can_use_tool` requests. | The host answers server requests. | The answer channel is Dream Studio's and is not reachable from the run's environment (work order e35ea1de). |
| Change the settings or hooks that govern it | Settings can set hooks and permissions; whether workspace settings can raise permissions was not tested. | `-c` overrides and `~/.codex/config.toml`; `--dangerously-bypass-*` flags exist. | The wrapper builds the provider's environment and arguments itself, passes no bypass flag, and treats provider settings as input it did not trust. Whether that is enough is `unverified`. |
| Read secrets in the environment or home folder | A child inherits the parent's environment unless the wrapper builds it. | Same; the wrapper can give an allow-list. | The wrapper builds an allow-listed environment. Files under the home folder remain readable by the provider's own tools: uncontained. |
| Spend tokens | Cost is reported per turn; token fields not read. | Token usage is in the protocol schema; values not read. | Measured usage is recorded when the provider reports it and `unmeasured` when it does not. A budget cap such as `--max-budget-usd` exists in Claude Code's help but is the provider's own enforcement, not Dream Studio's. |
| Claim work it did not do | Not an action. | Not an action. | Claims are compared with the diff; only checks Dream Studio ran count as evidence. |

## Where the wrapper is blind, stated plainly

- The stream and the approval requests are the provider's account of itself. A provider that performs an action
  without emitting an event or an approval request leaves no trace in them.
- Dream Studio's evidence for an action it did not observe is the final tree. That proves the file changed, not who or
  what changed it, and not what else happened.
- Provider-side hooks run inside the provider and can be disabled or altered by the provider's own configuration.
  Studio-managed admission therefore does not rely on them (work order e92de3c6). They may add information.
- A real Claude Code run loaded the operator's installed plugins and user-level agents (read from its `init` event,
  2026-12-20). Their hooks, if any, can run inside the provider process. Studio treats anything they do as untrusted
  and unobserved; mediation does not depend on them, and they are not a control. Whether the provider can be started
  without them is open.

## Code the checks run

A check executes tests, and in a Studio-managed run the tests were written by the provider. That code runs on this
machine as the owner with an allow-listed environment and a timeout, and with no sandbox (`isolation: none` on every
check result). Whatever the mediated tools are denied, that code is not denied. Specifically, it can:

- read the owner approval key and mint an approval;
- name the target repository by path and move its ref;
- rewrite the evidence record, hashes included.

What Studio does about it, and what that does not cover:

- A pytest check passes only when pytest exits 0 AND its own final summary line shows at least one passed test and no
  failure or error. The word "passed" elsewhere in the output is not a result. A provider-written `conftest.py` that
  forces the exit code over a failing test is therefore caught. Test code that also forges the summary line is not: a
  failing test with an `atexit` hook that prints a `1 passed` line, or a local `pytest.py`, was reproduced by the third
  reviewer without any conftest (the same unsandboxed-code class).
- The workspace, its repository configuration and any file git ignores are reset to the captured state after every
  check and before every capture, and Studio's git calls ignore `GIT_*` variables from the environment and replace
  refs. A directory junction created inside the clone by code that can run a shell is followed by `git add` and its
  contents would be captured; that needs a way to create the junction, which the mediated tools do not give.
- The workspace is reset to the captured tree after every check, so a file or commit a check leaves behind does not reach
  the next check or the promotion. A check that moves the tree it was asked to check does not pass.
- Studio holds the last hash it wrote in memory and refuses to extend a record that no longer ends there, so a rewrite
  during the run stops the run (`EvidenceTampered`, exit code 3). The file is checked against that hash again before
  anything is promoted and when the run returns, so a process a check left running that cuts or rewrites the record
  afterwards is caught before promotion. A rewrite after the run has returned, or by an attacker who can also change
  this process's memory, is not covered, and the leftover process itself is not killed.
- Nothing stops that code from moving the target ref or reading the key. Closing it needs the checks to run in a
  sandbox that cannot see the target repository or the Studio home (`core/gates/lane_sandbox.py` is the candidate and
  is not wired). Until then, run a task only on a repository where you would run its tests anyway, and treat a verified
  result as "the checks Studio ran passed", not as proof the provider did nothing else.

## What is enforced at the artifact boundary

1. The target ref changes through Dream Studio's promotion. This holds against the provider's mediated tools. It does
   not hold against code a check runs (above).
2. Promotion requires a verdict for the exact tree being promoted. A tree that changed after the check has no valid
   verdict.
3. A verdict of FAIL, or UNVERIFIED because required evidence is missing, blocks promotion. An owner-approved exception
   is a separate record created through the owner channel.

## What this does not cover

- A provider that damages something outside the workspace or sends data off the machine. First slice: reported as
  uncontained, not prevented.
- A defect in the git or filesystem layer the isolation relies on.
- An attacker who can already write the evidence store or the target repository directly.
