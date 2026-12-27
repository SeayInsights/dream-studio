# Hook Runtime

Dream Studio no longer registers Claude Code hooks or installs a Git pre-push hook. A provider's own session hooks are not verification evidence. The harness records and checks provider work from outside the provider process.

## Reinstall behavior

`ds doctor --fix` removes only Studio-owned hook commands from the Claude settings file. It preserves commands owned by other tools. When a prior Studio install recorded copied hook files in its manifest, the installer retires those entries; old entry scripts may remain as safe stubs for sessions that started before reinstall. An unchanged, manifest-owned Git pre-push hook is backed up before removal. Edited or unowned files are not deleted.

The hook handler source (`runtime/`, `hooks/`) has been deleted from the repository. Nothing in the harness depends on it.

## Gate execution

`canonical/policies/pre-push.yaml` is a Studio harness policy. Run it directly with `py -m core.gates.pre_push`; CI runs the applicable checks. The retired `hooks/git/pre-push` source and `ds workflow` command are not part of this path. A model statement that a check passed does not replace the runner's result.

The hook retirement is covered by `tests/unit/health/test_retire_studio_hooks.py`. See [the gates reference](reference/gates.md) for the current invocation and evidence fields.