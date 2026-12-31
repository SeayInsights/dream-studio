# Improvement Model — Phase 19 Gap/Learning Loop

**Last reviewed:** 2026-12-31 — DEF-78: the session-close writer `end_session` and the SI recorders are gone; the wiring section says `run_session_end_analyzers()` has no caller and nothing runs the four phases

## What This Is

Dream Studio improves its skills over time by detecting operator friction patterns
and proposing targeted extensions. Improvements are layered extensions stored in
`ds_user_extensions` — **canonical SKILL.md files are never modified**. (Nothing applies an
active extension at dispatch now: the loader was removed in #1114, see below.) This preserves the deterministic skill base while enabling personalized
adaptation.

---

## The Four-Phase Loop

```
 Session ends
     │
     ▼
[Phase 19.2] FrictionSignalHarvester.harvest()
     │  writes to: ds_friction_signals
     │  detects: dismissed_finding, partial_completion, pattern_gap
     ▼
[Phase 19.3] GapClassifier.classify_all()
     │  updates: ds_friction_signals (classified_as, classification_confidence)
     │  outputs: capability | personalization | onboarding
     ▼
[Phase 19.4] WorkflowPatternAnalyzer.analyze()          ← wired in WO-LEARN
     │  writes to: ds_workflow_pattern_signals
     │  detects: always_paired, post_completion, pre_close
     ▼
[Phase 19.5] RetroactiveValidator.increment_for_session()
     │  increments: ds_user_extensions.past_wo_count for experimental extensions
     │  auto-validates when past_wo_count ≥ 5 (Decision 6 threshold)
     ▼
 run_session_end_analyzers() returns
```

**Status: nothing runs this loop.** `run_session_end_analyzers()` is defined and tested, but
nothing in this repository calls it (see the wiring section below). All four phases are
**fail-open** — one phase erroring never stops the next. Each phase uses its own connection (from `get_connection()`) and closes it
in a `finally` block.

---

## Operator-Gated Step: confirm_signal()

The loop is intentionally NOT fully automated. After GapClassifier classifies a
signal, an operator confirms it via:

`GapClassifier.confirm_signal()` does this, but nothing calls it today except tests: the
`ds learn review` / `ds learn confirm` commands that called it were removed (#998), so there is
no operator entry point.

`confirm_signal()` creates a `ds_user_extensions` row with `status='proposed'`. The
extension ID is linked back to the friction signal.

**Why this gate exists:** False positives in gap classification would cause spurious
extensions. The operator confirmation ensures the inferred gap is real before
resources are spent on synthesis.

---

## Extension Lifecycle

```
proposed → experimental → active
              ↑
              │  RetroactiveValidator auto-promotes after past_wo_count ≥ 5
              │  and current_eval_score ≥ baseline * 0.95
              │
              └─ user_confirmed_at required for active status
```

Extensions in `status='active'` are NOT applied at dispatch: the expansion layer's loader
had no caller left and was deleted with the extension compilers (#1114). `core/expansion`
keeps only validation (`RetroactiveValidator` promotion) and the description-collision
check. An active extension never patches SKILL.md.

---

## Wiring of run_session_end_analyzers() (no caller)

Location: `core/event_store/event_writer_sessions.py` → `run_session_end_analyzers()` (Phase 19 blocks).
The session-close writer `end_session` that used to run them inline was removed (it had no caller
outside the tests). Nothing replaced it: no `on-session-end` worker and no `--analyze` entry point
exists in this repository, and no code calls `run_session_end_analyzers()` outside its tests, so
these four phases do not run in an installed Dream Studio. A caller must be written, off the hook
path (the pattern analyzer scans every events row and was measured past three minutes), before the
loop produces signals.

Order is load-bearing:
1. FrictionSignalHarvester — capture raw signals
2. GapClassifier — classify what was captured this session
3. WorkflowPatternAnalyzer — detect co-occurrence patterns (cross-session, uses canonical_events)
4. RetroactiveValidator — increment experimental extension counters, trigger validation when threshold crossed

---

## reg_workflows and track_workflow_success (removed)

The `reg_workflows` catalog table, `hydrate_registry.py` and `get_workflows_by_category` are gone
(migration 142 drops the table), and `track_workflow_success` (deleted in wave 8) was not restored.
Whether workflow invocations are effective is covered by `ds_workflow_pattern_signals` (confidence
scores over co-occurrence counts) and `RetroactiveValidator` (eval score delta), which read
`canonical_events` (skill.invoked + session boundary events) directly.

---

## record_learning_event() / record_skill_evaluation() (removed)

These two Shared Intelligence recorders and the `learning_event_records` and
`skill_evaluation_runs` tables they wrote were dropped (migration 142 drops both tables). The
learning signal path is the Phase 19 pipeline above: `FrictionSignalHarvester` and `GapClassifier`
for friction, `RetroactiveValidator` for extension validation.

---

## Table Reference

| Table | Owned by | Purpose |
|-------|----------|---------|
| `ds_friction_signals` | FrictionSignalHarvester (write) + GapClassifier (update) | Raw friction + classification |
| `ds_workflow_pattern_signals` | WorkflowPatternAnalyzer | Skill co-occurrence patterns |
| `ds_user_extensions` | GapClassifier.confirm_signal() (write) + RetroactiveValidator (update) | Proposed/experimental/active extensions |

---

## Where Improvements Live

The improvement does NOT live in:
- skill and workflow files in the optional dream-agent-skills catalog — canonical, immutable
- `~/.claude/skills/` — adapter projection, regenerated by `ds update`

The improvement lives in:
- `ds_user_extensions` (DB row, `status='active'`)
- Not applied at dispatch (the loader was removed, #1114); validated and promoted by `core/expansion`
