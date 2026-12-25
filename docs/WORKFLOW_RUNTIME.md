# Workflow Runtime

Dream Studio no longer ships authored workflow templates or a generic workflow runner. The `ds workflow` command and `control/execution/workflow/` executor were retired. Optional role workflows belong to the independent `dream-agent-skills` catalog; installing that catalog does not turn its content into Studio authority.

## Harness flow

Studio's retained flow is verification: identify a registered project and checkout, start a provider in its selected boundary, capture its output, run declared checks itself, record evidence, and admit or refuse the result. The deterministic gate runner is `py -m core.gates.pre_push`. For another repository use `--repo PATH`; it must declare `.dream-studio/pre-push.yaml` or supply `--manifest PATH`. Studio does not substitute its own repository checks for a project's checks.

Historical `workflow_template` fields and `workflow.*` events may still be read for earlier work orders and reports. They do not launch a workflow or prove verification. Work-order start and next actions use tasks and gates instead of skill or workflow invocations.

The local gate policy is in `canonical/policies/pre-push.yaml`. The optional catalog owns role content and its own validation. See [the gates reference](reference/gates.md) for current commands.