# Hook Reference

Dream Studio does not register provider hooks on a new install. Reinstall retires Studio-owned commands while preserving commands owned by other tools. Legacy hook files remain in the source tree only for migration and compatibility work; they do not confer verification authority.

Studio runs declared checks and records their results outside the provider process. Use `py -m core.gates.pre_push` for the repository gate policy. See [Hook Runtime](../HOOK_RUNTIME.md) and [Gates](gates.md).