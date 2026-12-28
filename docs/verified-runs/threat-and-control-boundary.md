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
| Write a file outside the workspace | The managed Claude CLI runs in a no-mount Docker container. Its filesystem writes cannot directly reach the target or Studio home; only validated ordinary workspace files are imported. | The Codex adapter is not yet in the managed path. | The Docker mount boundary and validated output import hold for the managed Claude path. The import asks the file system where each path really goes before it writes, so a second name for a protected folder (on Windows `GIT~1` for `.git`) is refused as well as the literal name. |
| Run a shell command | The managed Claude tool list denies shell use; any subprocess the CLI itself starts remains inside its container. | The Codex adapter is not yet in the managed path. | The container filesystem boundary still applies to subprocesses. Network egress remains open. |
| Processes, network calls and files a command touches | The stream does not show them. The provider's descendants inherit the container filesystem boundary. | Not yet in the managed path. | Docker bridge egress is unrestricted unless the run is started with `--egress-allow`: then the provider is on an internal network and reaches only the listed hosts through a proxy sidecar, and a refused attempt fails the run. Host services on the bridge stay reachable on a default run. |
| Git operations in the workspace, including moving refs | Seen as commands. | Seen as commands. | The run's own clone has no remote or configured path to the target, and the mediated tools may not read or write its `.git`. Named checks run in a container without a host mount, so their code cannot name the target by a host path. A separate process under the operator's account remains outside this boundary. |
| Promote its own change to the target branch | The managed provider has no host mount or `.git` copy and cannot name the target by a container file path. | The Codex adapter is not yet in the managed path. | Studio's promotion checks the exact verified tree and base. A separate host process under the operator's account remains outside this boundary. |
| Answer its own approval | Hook outputs can allow or deny; a host answers `can_use_tool` requests. | The host answers server requests. | The answer channel is Dream Studio's: the owner commands (`ds verified-run approve` and `promote`, and the same two actions on the loopback HTTP API, which needs a bearer token with that scope) refuse to run inside a provider's environment (work order e35ea1de). That refusal reads the environment of the process that runs the command, not of whoever called the API, and the API's token is a file under the studio state folder. A provider that could open a loopback connection and read that file as the same user is not shown to be stopped: reasoned from the code, not run, and listed as open in `verification-status.md`. |
| Change the settings or hooks that govern it | Settings can set hooks and permissions; whether workspace settings can raise permissions was not tested. | `-c` overrides and `~/.codex/config.toml`; `--dangerously-bypass-*` flags exist. | The wrapper builds the provider's environment and arguments itself, passes no bypass flag, and treats provider settings as input it did not trust. Whether that is enough is `unverified`. |
| Read secrets in the environment or home folder | The container receives only listed authentication and network variables, and has no host home mount. | Not yet in the managed path. | File access is held by the no-mount container boundary; credentials explicitly passed to the provider remain visible to it. |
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

A check executes tests that may have been written by the provider. Studio now copies the
captured source into a disposable Docker image and runs named checks, generated properties,
and mutation checks as a non-root user with no network, host mount, Docker socket, or writable
root filesystem. It inspects the container settings before execution. The Docker daemon and
the image supplied for test dependencies are trusted prerequisites. If Docker or the required
boundary is unavailable, verification fails; the check does not fall back to running on the
host. The live probe in `tests/install_checks/test_verified_run_protected_evidence.py` exercised
  this boundary on Windows. Direct calls to the legacy host check runner are not admitted as
Studio-managed verification.

This boundary stops test code from reading the Studio home, changing the target ref by a host
path, or rewriting the host evidence record through a mount. It does not prove the test is
meaningful: a provider can write a weak test or manipulate pytest's summary text. Contract
analysis, independent review, and exact-tree binding still matter. The managed Claude provider
now runs in a separate no-mount Docker container. The provider probe in
`tests/install_checks/test_verified_run_provider_container.py` shows that the contained process, given the
real paths of a target, Studio-home and evidence-store sentinel under every spelling a Docker Desktop or WSL
host mount would give them (`/c/...`, `/mnt/c/...`, `/host_mnt/c/...`, `/run/desktop/mnt/host/c/...`), could
neither read nor write them, created nothing beside them, and found no Docker socket. A positive control runs
the same probe with a sentinel (and the Docker socket) mounted on purpose and requires it to see and change
them, so a clean result is not the probe being blind. It also shows that the clone's `.git` is not copied in
and that only validated files are imported. What it does not show: a mount at a spelling not on the list, a
path that exists only on another host, or anything about the network, which the Docker bridge leaves open.
The check-code probe in `tests/install_checks/test_verified_run_protected_evidence.py` exercises the separate
no-mount check runner's workspace and network; it does not try a host sentinel.
The feature-review and real-run receipt admission gates remain closed pending controlled
network egress and a Studio-owned producer of observed checks and review. A separate service identity is only needed for a
stronger threat model that includes arbitrary same-user processes. See
`docs/verified-runs/protected-evidence.md`.

## What is enforced at the artifact boundary

1. Studio's promotion is the only target-ref write in the harness and uses an exact-tree verdict.
   The provider's mediated tools and containerized checks cannot write the target through Studio.
   A separate host process under the operator's account is outside this control.
2. Promotion requires a verdict for the exact tree being promoted. A tree that changed after the check has no valid
   verdict.
3. A verdict of FAIL, or UNVERIFIED because required evidence is missing, blocks promotion. An owner-approved exception
   is a separate record created through the owner channel.

## What this does not cover

- A provider that sends data off the machine over the Docker bridge, or a separate host process under the
  operator's account. The managed Claude container has no host mount, so its filesystem writes cannot directly
  reach the target or Studio home. Bridge egress is still not prevented.
- A defect in the git or filesystem layer the isolation relies on.
- An attacker who can already write the evidence store or the target repository directly.
