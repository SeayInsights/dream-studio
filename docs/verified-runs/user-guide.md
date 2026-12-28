# Studio-managed verified runs: user guide

Status: written 2026-12-21 for work order ad9e5e37. Commands shown here are exercised by
`tests/unit/test_verified_run_cli.py` and `tests/unit/test_verified_run_end_to_end.py`, except the one real-provider
run, which is an install check (`tests/install_checks/test_verified_run_claude_real.py`).

## What it is

`ds verified-run start` gives one task to a coding agent inside its own clone of your repository, mediates every tool
call the agent makes, runs the verification commands you name on whatever the agent left, and records all of it in a
tamper-evident file. It then gives you a review of what was asked, what changed, what was checked and what is still
unproven. Your branch moves only if you ask (`--promote`) and the verdict is a pass for exactly the tree that was
checked.

It does not prove the agent's code is correct. A pass means: the agent finished under mediation, the named checks
passed on the final tree, each completion claim is recorded with the files that changed and the checks that ran
(it adds nothing the checks do not already show), and (for
Python) every added or changed function has a contract whose mapped tests were shown able to fail and no unresolved
likely duplicate. It says so itself in every review.

## Setup

* Git and Python (3.12 was used) with this repository's requirements. Isolated checks use the selected runtime's
  installed pytest and Hypothesis packages.
* For the Docker Claude Code provider: Docker and either `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` in the
  environment that starts Studio. The pinned provider image is built on first use. The host `claude` login is not
  copied into the container. Network access is required to build the image and contact the model API.
* On Windows, omitted isolation options select WSL bubblewrap for both the provider and checks. Set
  `--wsl-distro Ubuntu` to choose the distro; use explicit `--provider-isolation docker` and
  `--check-isolation docker` only when a contained Docker setup is intended.
  Install `bubblewrap`, Python 3, and a Linux Claude Code CLI in that distro. The Windows Claude CLI and its login
  are not imported. Provide a model credential in the Studio process environment. The harness stages the run clone,
  exposes only that copy to the provider, then validates and imports its output. A missing WSL runtime or boundary
  fails the run. Studio does not fall back to a Windows provider or check process.
  A CLI installed under `/opt/dream-studio-provider` is mounted read-only when present; a system CLI under `/usr`
  also works. On this PC the Linux CLI was installed in the dedicated `/opt` directory. A run that selects Docker
  checks stops before the provider starts when Docker or its image is unavailable.
* Authenticate the contained Linux CLI through the environment of the **Windows process that starts Studio**. For
  a Claude Console key, set `ANTHROPIC_API_KEY`; for a subscription token, run `claude setup-token` in a normal WSL
  shell and set `CLAUDE_CODE_OAUTH_TOKEN` in the Studio launch environment. Do not put either value in the repository,
  a command argument, or a chat message. Studio passes the value through a temporary secret file, deletes it before
  staging cleanup, and reports a failed run if deletion fails. The sandbox uses `HOME=/tmp` and cannot read WSL
  `~/.claude`, so a normal interactive Linux sign-in alone
  is not available inside it. See the [Claude Code setup](https://code.claude.com/docs/en/setup) and
  [authentication guide](https://code.claude.com/docs/en/quickstart).
* For the default Windows check runtime, install Ubuntu in WSL with `bubblewrap`, a running systemd user manager,
  Python 3, pytest, Hypothesis, and the target project's test dependencies. Install dependencies
  before starting a run: checks have no network access. A custom `--check-image` applies only to Docker checks.
* Not required: Dream Command, the agent and skill catalog, the Dream Studio authority database, any Claude hook.
  `ds verified-run capabilities` states this and creates nothing.
* Runs and records live under `<studio home>/verified-runs` (`--runs-home` to choose). That folder must be outside
  the repository you are working on. The owner key is kept there too, outside every workspace. The managed provider
  and check containers do not mount it.

## Run one task

```
ds verified-run start --repo path/to/repo --branch main \
  --provider claude --model haiku \
  --request "Add slugify_handle to handles.py" \
  --criterion "slugify_handle lowercases and replaces spaces with hyphens" \
  --check "unit=pytest tests/test_handles.py" \
  --max-attempts 3 --max-usd 0.50 --max-tokens 200000
```

* `--local-model NAME` (optional, off by default; `--local-endpoint` to move it from `http://127.0.0.1:11434`) lets a
  model served by Ollama on this machine summarize what the failing checks printed. The retry prompt then carries that
  summary and the last 400 characters of the raw output, labelled as machine-made. Without the flag the retry prompt
  carries no check output at all, and the endpoint is never contacted. The endpoint must be a loopback address (the
  output can hold secrets from the copied project), proxies and redirects are refused, and a model that is down leaves
  the prompt as it was. The summary is only ever prompt text: gates, verdicts and the record's check output do not
  change. There is no local-model triage of "trivial" diffs: skipping a paid attempt on a classifier's say would end
  tasks that might have passed.
* `--context PATH::SYMBOL` (repeatable) names a function the task is about. The first prompt then carries a packet of
  at most 12,000 characters: the function's source, the definitions of what it calls, what calls it, and the tests
  among those callers, read from the run's clone by `ds-rs context`. It is optional: without the `ds-rs` binary, or for
  a symbol it cannot find, the prompt is the request alone and the record's `note` entry says which. A retry prompt
  does not repeat the packet. Calls are matched by name, so the packet can be wrong where two functions share a name.
* A retry prompt is a delta: a gate that is new, or whose detail changed, is described in full (a changed detail by its
  new lines), a gate outstanding exactly as before is one short line, and from the second retry on the hunks the last attempt changed
  follow.
* A check's output is bounded to 4,000 characters in the record. When it is longer, the record keeps its first and last
  characters with a marker (`[... N characters omitted; full log kept as log-001-<program>.txt ...]`), and the whole
  output is stored as that file beside the record, named and hashed in a `note` entry. `show` reports a log that was
  removed or changed as a record problem. At most 40 logs of 2,000,000 characters are kept per run; past that the
  marker says `full log not kept`.
* `--max-attempts` is an upper bound. A task also ends early, as a retry limit, when an attempt fails with exactly what
  the one before it failed with: the retry prompt is built from what is outstanding, so another attempt would be asked
  the same thing. A change in what fails, even one gate, keeps it going.
* `--provider`, `--model`, `--request` and at least one `--criterion` are required. `--branch` must name a local branch
  of the repository: a passing run moves that branch, and a tag, `origin/main` or `HEAD` is refused before anything
  starts.
* `--check ID=COMMAND` is run on the resulting tree with a restricted environment (no API keys) and a timeout. Give
  at least one: a run with no check cannot be more than unverified. Commands are split with POSIX quoting; use forward
  slashes in paths. `pytest ...` runs pytest in the selected check runtime (WSL on Windows, Docker elsewhere); your own
  `-q`, `-v` and colour options are dropped, because the runner reads pytest's closing summary line and needs the
  quiet form without colour. An absolute path to a host program is refused, on every platform. A repository that holds a symbolic link (or, on
  Windows, a junction) is refused before the provider is started: the isolated checks do not accept a source with one.
* `--fast-clone` builds the run's clone from a copy-on-write (reflink) copy of the repository's objects instead of a byte
  copy, where the file system supports it (btrfs, XFS with reflink, APFS; implemented for Linux and macOS, not Windows,
  where the ordinary clone is used). It is off by default and falls back to the ordinary clone on any failure. The
  clone is the same: no shared inode with the target (checked), no remote, no hardlink. The request entry of the record
  says which method built it (`clone_method`).
* `--probe-spec FILE` (Docker checks only) runs a live probe of a web or API change. The file is JSON:
  `{"start": ["python", "app.py"], "port": 8000, "probes": [{"id": "home", "path": "/"}, {"id": "admin", "path":
  "/admin", "requires_auth": true}]}`; a probe may also set `method`, `headers`, `body`, `expect_status` (a list) and
  `ready_timeout_s`, `request_timeout_s`, `timeout_s` at the top. The captured tree is copied into the same no-network,
  read-only, non-root container the checks use; the app is started there by your command (never the provider's) and the
  requests go to it over the container's loopback, so it can reach nothing. A planned request answered 5xx, a
  `requires_auth` request (sent with no credentials) answered 2xx, a status outside `expect_status`, an app that does not
  come up, or a worker that does not run fails the `live_probe` gate, which no owner exception can waive. It sends only
  the requests you list, so it shows those paths behave, not that the app has no other hole.
* Contracts are required for new or changed Python functions unless you pass `--no-contracts`. The provider is told
  to write `studio-contracts.json` (summary, behaviors mapped to tests, a plan naming each check and its oracle). A
  test is named `path::test_name`, or `path::Class::test_name` (`path::Class.test_name` is read the same way). Tests
  it writes run in a separate no-mount Docker container or WSL namespace. Review whether those tests assert the
  right behavior before trusting a pass.
* A run that changes no file is unverified (gate `change`): there is nothing for the checks to say about the request,
  and promotion refuses an empty change either way. The owner may waive the gate when no change was wanted.
* `--check-isolation wsl` copies the captured tree into a temporary snapshot and runs named, generated, baseline,
  and mutation checks inside a no-network bubblewrap namespace. It mounts the snapshot read-only and hides Windows
  drives and Studio evidence. A systemd user scope limits each check to 1 GiB of memory, 128 processes, no swap,
  and a 200% CPU quota; the run timeout also applies. A boundary probe runs before each check. If WSL, bubblewrap,
  the systemd user manager, or Linux test dependencies
  are unavailable, the check fails and the run cannot pass.
  Before a provider starts, preflight uses the clean committed run clone to import pytest and Hypothesis, collect the
  project's existing tests, and run selected checks in the same boundary to detect missing Linux packages. Untracked
  files from the live checkout are absent. Existing assertion, syntax, and import errors in project code remain work
  for the provider. A selected check whose Linux command, Python module, or test dependency is unavailable stops before
  a provider attempt. A dependency introduced by new provider-written code can still fail a later check.
* The exit status of `start` is 0 only for a pass. A review is printed; `--json` prints the same data.
* `show` and `list` exit 0 only when every record they read verifies. A record that was changed, or that does not
  match the `--anchor` you give, exits 3; one that verifies but is not shaped as Studio writes it exits 1. With
  `--json` that is an error answer with no run data (`evidence_tampered`, `record_unreadable`,
  `records_do_not_verify`), so `show RUN --anchor HASH && trust` stops where it should. `list` as text still prints
  every row.
* The run id, the record's path, the clone's path and the **head hash** are printed. Copy the head somewhere the agent
  and the run folder cannot write (a note, a ticket). `ds verified-run show RUN --anchor <the head hash printed at the end of the run>` then detects a record
  that was rewritten whole or cut short, which the record alone cannot show.

## Choose a provider

| Provider | Status | What is established |
|---|---|---|
| `claude` with Docker | Implemented | Runs headless in a no-mount Docker container with `--permission-prompt-tool stdio`, a fixed tool set, no MCP, no slash commands. The no-mount boundary and mediated edit passed a Windows live probe on 2026-12-23. Earlier real model runs on 2026-12-20 and 2026-12-21 used the host process, so model authentication and a full real run in the new container still need a live check. Select both Docker isolation options on Windows. |
| `claude` with WSL | Provider and check boundaries implemented | Live bubblewrap probes confirmed that the provider sees only its staged workspace and that checks run without network or Windows drives. The Linux Claude CLI version was checked, but a full authenticated model run has not been tested. This is the default on Windows. |
| `codex` | Not implemented | Its app-server asks for approval of file changes and commands, but on the owner's Windows machine no Codex sandbox ran a shell, so an adapter cannot yet be shown to mediate it. See `provider-capability-map.md`. |
| API model | Not implemented | The adapter interface (`providers/base.py`) takes a provider with no process and no flags; a test runs such an adapter. |

A provider whose mode cannot be mediated is refused with the reason before it starts, and a run whose own report shows
an open path (a bypass permission mode, an extra tool, an MCP server) is stopped and fails the gate. It is not retried.

## Review the evidence

`ds verified-run show RUN` prints, in order: the requested outcome and criteria; the provider and model; changed files
with content hashes and, for Python, the functions added, changed, renamed and removed; duplicate candidates; the
contract and test-effectiveness results; every check that ran with its exit status; completion claims and why any is
unresolved; approvals (each denied tool call by name, a count of allowed ones, gate exceptions, duplicate overrides);
attempts and the reason a task stopped; spend; the verdict; and what the view does not show.

Besides the view, each attempt's record holds a `telemetry` entry: per model turn the token usage and the tool calls (with
whether each failed), and the API retries the CLI made before that turn. It is derived from the raw event log, and the
`evidence_record` gate fails if the entry is not what the log yields.

Read the gates, not just the verdict:

| State | Meaning | Who can clear it |
|---|---|---|
| `fail` | Something observed is wrong: a failing check, a contradicted claim, tampering, an unmediated provider path, a cap stop. | Nobody by exception. The agent fixes it, or the task stops. |
| `unverified` | The harness could not check it: no check ran, a claim has no linked verification, a file is in a language it does not analyse, the duplicate registry was not built. | The agent (by providing the missing verification) or the owner (by a recorded exception, where the gate allows one). |
| `pass` | The recorded evidence satisfies the gate. It does not say the code is right. | |

Spend shows billed, measured and estimated amounts separately, each with how many of the attempts it covers. An amount
the provider did not report is `unknown`, never zero. The Claude figure is a list-price estimate, not what you were
billed.

## Limits you should know before relying on it

* Contracts and the effectiveness check are Python only. The change analysis reads Python itself, and JavaScript,
  TypeScript and Rust through the Rust command line (`ds-rs`) when it is installed (`DS_RS_BIN`, or `ds-rs` on `PATH`):
  changes in those files pass the analysis and count for the claim review, but need no contract. Duplicate detection
  covers them too, with the same thresholds (which were measured on Python only): a new or changed function is compared
  with the functions of its own language family (JavaScript and TypeScript together, Rust, Python), exactly always and
  as a near copy when the binary prints structure grams. Without the binary those files are not indexed or searched. Without the binary, and for every other language, the analysis is `unverified` for those files,
  by name. A JavaScript, TypeScript or Rust file that does not parse after the change is `unverified` too.
* Setting `DS_NATIVE_CONTAIN=1` runs a check's command under the Rust containment (`ds-rs contain`: a Job Object on Windows,
  a session and a group kill on POSIX) when a `ds-rs` that has the command is installed, and gives the same result as the
  default Python path (`tests/install_checks/test_native_contain.py` compares them). It is off by default, and without
  the variable or the binary the check runs as it always did.
* Language diagnostics are optional evidence. When `pyright` (Python), `tsc` (TypeScript, with a `tsconfig.json`) or `cargo check` (Rust, with a
  `Cargo.toml`) is on `PATH` and a file of that language changed, it is run on the base tree and on the run's tree and only
  the errors the run introduced count. A new unresolved import or name (`reference_integrity`) fails the attempt before
  contracts, mutation and the duplicate search are run, and the provider is told which; any other new error fails the
  `diagnostics` gate. A tool that is absent is not run and nothing is said; one that times out, or cannot check this
  change, leaves the run `unverified` (waivable). `cargo check` is not run on a tree with a build script, a procedural
  macro or a `.cargo` configuration, because it would run the provider's code on this machine. `--no-diagnostics` turns
  all of it off.
* Only mediated tool calls are observed. The changed-file list compares base and final trees; it is not a capture of
  every action. The managed Claude process has no host mount, but its Docker bridge network can still reach more than
  the model API. Protected review and real-run admission stay closed while that gap and the independent reviewer remain.
* Studio-managed checks run in a disposable Docker container or a WSL bubblewrap namespace with no host mounts or
  network. The Docker container is non-root with a read-only filesystem; WSL checks use a read-only workspace and
  the distro's Linux test runtime. If the selected boundary or dependencies are unavailable, verification fails;
  tests do not fall back to running on the Windows host. The default Docker image has Python, pytest and Hypothesis;
  `--check-image` selects an image with a project's other test dependencies. A test the provider wrote may still be
  weak or forge pytest output, so a passing test is not proof that its assertions are useful.
* The provider receives a staged copy inside a contained runtime and cannot access the Windows drive from WSL.
  Provider network access is still needed for the model API and, by default, is not restricted to that destination.
* `--egress-allow HOST` (repeatable; `--egress-port N` for ports other than 80 and 443) restricts it, for Docker provider
  runs only. The provider container is put on an internal Docker network (one with no route out) together with a
  sidecar running `ds-rs egress`; the provider is given the proxy through `HTTP_PROXY`/`HTTPS_PROXY` and has no other
  way out. The proxy reaches only the listed hosts and ports and never a loopback, private or link-local address, and
  records each attempt (host, port, method, path without its query, status, bytes) in `egress-trace-N.jsonl` beside the
  record, hashed into it. Any refused attempt fails the `egress` gate, which no owner exception can waive. HTTPS is a
  tunnel, so its content is not recorded, and no header or query string is written. The sidecar image is built from
  `rust/` on first use (minutes), so a checkout without `rust/` cannot use the option. The list must include the
  model API host (for example `api.anthropic.com`) or the provider cannot work; off by default.
* Token and spend caps are checked between attempts; a single long turn cannot be stopped by them. A cap with no usage
  reported stops the task. An attempt that passes but leaves the task over a cap (or with a cap that could not be
  measured) keeps its verdict, is printed as `OVER BUDGET`, and is not promoted by `--promote`; wall time spent judging
  an attempt is counted only after the fact. A total exactly at a cap uses the budget up (no further attempt starts)
  but is not over it. A usage figure that is not a quantity spent (NaN, infinite, negative, too large for a number) counts
  as not reported, so a cap that needs it stops the task; a `--max-*` value must be finite and above zero.
* A `--check` whose command cannot be started (a program that is not there) is recorded as a check that did not run and
  fails the checks gate; the run still ends with a verdict. Nothing validates the command before the provider runs, so
  a mistyped one costs the run.
* The duplicate thresholds come from small samples read by one person (`duplicate-threshold-measurement.md`). A small
  deliberate rewrite of a copy (inverting a guard clause, a conditional expression for an `if`) can fall under the near
  threshold and is then not flagged. Logic at module level that is not a def, or a lambda bound to a name, is not
  analysed as a function.
* The record is tamper-evident, not immutable. `show` and `list` on a record that does not verify say so and do not
  interpret what it holds. An owner command on a record whose entries are not shaped as Studio writes them (one
  rewritten with its hashes recomputed, which a read with no anchor cannot tell from the original) refuses.
* The mediated Glob and Grep refuse any pattern that could name `.git` or the tool's settings folder, on purpose and
  more widely than strictly needed: `*.*`, `src/*.*` and `**/*t*` are refused because they can match `.git`. Ask for a
  folder or an extension (`src/**/*.py`) and the search works. A pattern is read both as a case-sensitive and a
  case-insensitive glob, and `[^x]` as a negation, so `.gi[!T]` is refused too. Whether the real tools would have
  matched `.git` on those patterns was not tested. A `:` in a path part is refused everywhere. On Windows the policy also refuses Windows device names (`CON`,
  `aux.txt`, `COM1`, `COM¹`), NTFS stream names and 8.3 short names (`GIT~1`, so `foo~1/*.py` is refused as well);
  elsewhere those are ordinary names.
* An owner's override of a flagged duplicate is available only through the Python API; `approve` waives gates, not
  duplicate flags.
* `approve` and `promote` refuse a process that carries the provider marker. The managed Claude provider now runs in
  a no-mount container, so it cannot read host credentials by a file path. The marker remains only an accidental-call
  guard. An arbitrary host process under the operator's account can clear it, and provider network egress is not yet
  restricted to model APIs. The protected evidence admission flags remain closed.

## Approve, promote and read a marker

A run that ends `UNVERIFIED` because of a gap only you can accept (for example, the duplicate check could not run)
can be waived, one gate at a time, after the fact:

```
ds verified-run approve RUN                       # list the gates you may waive
ds verified-run approve RUN --gate duplicates     # waive one for this run and this tree (asks; --yes skips the prompt)
ds verified-run promote RUN --anchor HASH         # HASH is the head printed when the run ended; moves the target branch if the verdict allows it
ds verified-run marker PATH                       # managed | not_managed | unreadable
```

* `approve` answers once: a second `approve` of the same gate says `already approved` and issues nothing. A failed gate,
  a gate that cannot be waived and an unknown gate are refused, and the refusal names why. So is a gate whose waiver
  would change nothing because the run also has a failed gate, a gate that cannot be waived, or is over its budget:
  `approve RUN` with no gate then prints those reasons instead of an empty list. Both commands need your explicit yes:
  `--yes`, or typing `yes` at a terminal. With no terminal and no `--yes` they refuse.
* A task given no named check can end no better than `UNVERIFIED`. The open gates are the missing check and the claim
  with nothing to link to (and the duplicate check, when no registry was given). Those are not retried, because the
  agent cannot supply a check the task never named; a missing contract or a weak test is, as it is with a named check,
  so such a run ends after one attempt unless something the agent can fix was outstanding. A waiver is per gate, so
  each needs its own `approve`.
* `promote` decides again from the record. Gates that can be recomputed from the record are, so a cap stop or a rewrite
  recorded after the verdict still counts, and an over-budget run is not promoted. Each waiver is written to the record
  as an `exception` entry and the `promotion` entry cites it. A refusal is written to `owner-actions.jsonl` beside the
  record, not into the record, so it does not move the head you anchored. A run is promoted once, whether `promote` or
  the run itself (`--promote`) did it. Promotion refuses a file the run adds where your checkout already has a file git
  does not list (an excluded file, a file where a folder would go, a link or junction where a folder would go, even a
  dangling one), however the run spelled the path.
* Every way a promotion cannot go ahead is a refusal that says why: a dirty checkout, a moved branch, a target branch
  or folder that is gone, a checkout with a file marked assume-unchanged (git does not report edits to one, so
  promotion cannot tell whether it would overwrite your work), a checkout that could not take the result. In the last case the checkout is put back to the
  branch tip, and if even that could not be done the refusal names the checkout and the command that restores it.
  `start --promote` that is refused after the run prints the run, the record and the head, then `PROMOTION REFUSED`,
  and exits 1; `promote RUN` can be used once the cause is fixed. Every refused `approve` or `promote` of a run that has
  a record is logged in `owner-actions.jsonl`; one for a run id with no record folder is not, so a mistyped id creates
  nothing.
* `marker` reads the file Studio leaves beside each run workspace. A directory that claims to be a Studio run (its
  branch is `studio/run/...`, or a marker file sits beside it) but whose marker is missing, unparsable, another run's
  or inconsistent is `unreadable` (exit 1), never `not_managed`.
