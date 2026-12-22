# Feature development and review process

New planned work orders of type `saas_feature`, `api_endpoint`, `authentication`,
`data_pipeline`, `game_mechanic`, `ui_component`, or `ui_page` carry
`[review-process: feature-v1]` in their authority description. Existing work
orders and defect work orders retain their previous process. This marker is
written by `core.work_orders.mutations.create_work_order`, including its API
callers, so an agent adapter cannot omit it by avoiding the CLI.

## Before code

Create the work order, then submit a UTF-8 JSON brief:

```text
ds work-order process brief <work-order-id> --file brief.json
ds work-order start <work-order-id>
```

The brief is a versioned authority artifact. Start refuses a marked work order
until the latest brief is complete. A review dispatch locks that brief; a design
revision starts a new work order so the old review cannot certify a new design.
The JSON fields are:

| Field | Required evidence |
|---|---|
| `feature`, `owner`, `spec`, `outcome` | The owner, governing spec or ADR, and what a user gains. |
| `success` | `metric`, `source`, `target`, `readback_due` (ISO date), and an executable `real_run_check`. |
| `scope` | `in`, `out`, and the `next_step` the work must leave possible. |
| `future_fit` | Each component marked `F` (future), `N` (now), or `S` (speculative). `N` needs its dependency, replacement cost, and revisit trigger; `S` needs a reason. |
| `riskiest_assumption` | Claim, real check, check date, and result. |
| `failure_modes` | At least one case for each of data, time, versions, environment, dependencies, and actors. Each case names expected behavior and a test or a written reason for none. |
| `change_impact` | Callers, old clients, upgrade, rollback, and what rollback leaves behind. |
| `new_capabilities`, `threat_note` | New actors, reach, scale, chaining, guard, monitoring, and the design-time threat. Use an empty list if no new capability exists. |
| `security_boundary`, `privacy_impact`, `untrusted_content` | Whether this changes a security boundary, which customer-data classes it touches, and how untrusted text read by agents is handled. |
| `workarounds` | For each temporary path: outside condition, version, regression test, exit ticket, and how paths stay aligned. Use an empty list if none exists. |
| `words_to_keep_true` | Statements in docs, comments, specs, or changelog whose truth must be checked. |

`ds work-order process status <id>` shows the current brief version, recorded
evidence, verified evidence, and missing outcome evidence. `ds work-order process due` lists work orders whose
planned 30-day readback is due and still unrecorded.

## Review rounds

The first dispatch asks every relevant lane. After reviewers answer, the chair
submits a JSON round decision with `round`, `sha`, `chair`, and `findings`. Every
actual finding must appear exactly once with `reviewer`, `lane`, `severity`
(`Blocker`, `Major`, `Minor`, or `Question`), and `disposition` (`kept` or
`duplicate`). A duplicate also names `duplicate_of`. Any Minors require one
`minor_note`; repeating one cannot promote it by repetition.

```text
ds review --dispatch --work-order <id>
ds work-order process round <id> --file round-decision.json
```

Blockers and Majors require a code fix. The existing answer recorder reruns the
finding's reproduction against the new review image and checks a replacement
test against both old and new images. A follow-up dispatch is limited to the
committed fix delta and lanes that raised significant findings. Minors and
Questions remain recorded without starting another round.

Two rounds are the normal limit. A third requires a new Blocker in round two and
a recorded pause. If round two has more than half as many significant findings
as round one, further dispatch is refused so the brief and design can be
revisited. A fourth round is always refused. The review status remains blocked
while a significant finding or an ungraded round remains.

## Before admission

Run the exact command in the brief against the dispatched image and record its
actual exit status and output hash:

```text
ds work-order process real-run <id> --file real-run.json
```

`real-run.json` has `{"command": "<exact success.real_run_check>"}`. This is a
container run of the reviewed commit. If the feature's real environment cannot
be represented by that image, the work order remains blocked until a suitable
check is added; a claimed manual pass is not substituted for executed evidence.

Every marked feature also calls `ds work-order verify <id>` for a fresh AI
review. The command and real-run command record results in authority, and
status reports whether those records match the reviewed commit. **These records
cannot yet admit a feature.** The generic artifact writer accepts caller supplied
generator metadata, and a local coding agent can write the same authority
database. A forged passing verdict or real-run report can therefore look like
one produced by the verifier. The gate fails closed even when both records look
valid. The credentialed lane review still reruns its reproductions in the
reviewed image; its reviewer credential does not establish the provider's
process identity.

To enable admission, the producer must execute outside the agent's writable
boundary, write an attestable receipt for the exact work order and commit, and
keep its signing or storage authority inaccessible to the agent. The gate must
validate that receipt and refuse a generic artifact copy. On this machine,
process separation under the same user and a hash-chained file alone do not
provide that boundary. Until it exists, planned feature work orders using this
protocol remain blocked at admission.

## After release

Record the actual release date and its evidence first. The 30-day timer uses
that date; the brief's planned date is only a planning target.

```text
ds work-order process release <id> --file release.json
```

`release.json` has `released_at` (ISO date) and `evidence` (the release record
or deployment URL). At the resulting readback date, submit the observed value,
the same source named in the brief, and the number of follow-up bugs:

```text
ds work-order process outcome <id> --file outcome.json
```

`outcome.json` has `observed_at` (ISO date), `actual`, `source`, and a
nonnegative `followup_bugs` count. An observation before the planned date is
refused as the 30-day readback. Status reports finding counts by severity,
lane, and reviewer, alongside the post-merge bug count. The 30-day outcome is
pending until that date; a green code gate does not invent product success.

The lane questions live in `canonical/review_lanes.yml`, generated from
`scripts/seat_lanes_data.py`. More proposed lanes need a concrete verified
precedent and an enforcement method before joining the registry. Dependency
vulnerability scanning already runs in PR smoke and full CI; this process does
not duplicate it as a judgment question.
