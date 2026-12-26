"""Remove Studio-owned legacy Claude hooks while preserving other providers' hooks."""

from __future__ import annotations

import json

from core.config.paths import claude_config_root
from interfaces.cli.setup_shared import REPO_ROOT

SETTINGS_JSON = claude_config_root() / "settings.json"
UNINSTALL_HOOK_PACKS = ("quality", "code-health", "apps", "core")


def step_uninstall() -> int:
    """Remove Dream Studio hook entries and projection files. Leaves user hooks untouched."""
    import shutil

    print("[dream-studio] Uninstall")
    print()

    removed_hooks: list[str] = []
    kept_hooks: list[str] = []
    removed_files: list[str] = []
    errors: list[str] = []

    # 1 — Remove DS hook groups from ~/.claude/settings.json
    if SETTINGS_JSON.exists():
        try:
            with SETTINGS_JSON.open(encoding="utf-8") as fh:
                settings: dict = json.load(fh)
            hooks_section: dict = settings.get("hooks", {})
            changed = False
            for event_type, groups in list(hooks_section.items()):
                keep = []
                for group in groups:
                    if group.get("dream_studio_managed"):
                        for hook in group.get("hooks", []):
                            removed_hooks.append(f"{event_type}: {hook.get('command', '')[:60]}…")
                        changed = True
                    else:
                        for hook in group.get("hooks", []):
                            kept_hooks.append(f"{event_type}: {hook.get('command', '')[:60]}…")
                        keep.append(group)
                hooks_section[event_type] = keep
            if changed:
                with SETTINGS_JSON.open("w", encoding="utf-8") as fh:
                    json.dump(settings, fh, indent=2)
                    fh.write("\n")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"settings.json: {exc}")
    else:
        print("  settings.json not found — skipping hook removal")

    # 2 — Remove .claude/hooks/ DS projection subdirs (gitignored, DS-owned)
    projection_root = REPO_ROOT / ".claude" / "hooks" / "runtime" / "hooks"
    for sub in UNINSTALL_HOOK_PACKS:
        sub_dir = projection_root / sub
        if sub_dir.exists():
            try:
                shutil.rmtree(sub_dir)
                removed_files.append(str(sub_dir))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{sub_dir}: {exc}")

    # 3 — Remove .plugin-root
    plugin_root = REPO_ROOT / ".claude" / "hooks" / ".plugin-root"
    if plugin_root.exists():
        try:
            plugin_root.unlink()
            removed_files.append(str(plugin_root))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{plugin_root}: {exc}")

    # Report
    print(f"  Removed {len(removed_hooks)} DS hook entries:")
    for h in removed_hooks:
        print(f"    - {h}")
    print(f"  Kept {len(kept_hooks)} non-DS hook entries intact")
    print(f"  Removed {len(removed_files)} projection files/dirs")
    for f in removed_files:
        print(f"    - {f}")
    if errors:
        print("  Errors:")
        for e in errors:
            print(f"    ✗ {e}")
        return 1

    print()
    print("Legacy Studio hooks retired.")
    return 0
