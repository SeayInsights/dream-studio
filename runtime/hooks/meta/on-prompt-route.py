#!/usr/bin/env python3
"""Hook: on-prompt-route — deterministic Studio command dispatch on an explicit trigger.

Runs under UserPromptSubmit via on-prompt-dispatch.py HANDLERS. Classifies the
prompt against command triggers in the optional catalog and writes a
<dream-studio-routing> block when one matches. Catalog skills belong to their
own installer or marketplace entry; merely having the catalog package on disk
must not route to skills the operator did not select. Native provider skill
discovery handles installed role packs. The legacy skill-trigger behavior is
available only with explicit DREAM_STUDIO_ROUTE_CATALOG_SKILLS=1.

Output: a plain-text <dream-studio-routing> block to stdout (added as context).
Fail-open: any error (missing PyYAML, unreadable packs.yaml, etc.) produces empty
output; the handler never blocks the prompt. Escape hatch: DS_ROUTING=0 disables.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path


def _get_plugin_root() -> Path:
    sidecar = Path(__file__).resolve()
    for _ in range(6):
        candidate = sidecar / ".plugin-root"
        if candidate.is_file():
            try:
                return Path(candidate.read_text(encoding="utf-8").strip()).resolve()
            except Exception:
                pass
        sidecar = sidecar.parent
    env = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parents[3]


_PLUGIN_ROOT = _get_plugin_root()


def _read_triggers(path: Path) -> list[str]:
    """Return the trigger strings (with trailing colon) from a metadata.yml."""
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return []
    out: list[str] = []
    for item in data.get("triggers", []) or []:
        if isinstance(item, str):
            t = item.strip()
        elif isinstance(item, dict):
            # unquoted "keyword:" parses to {keyword: None}
            keys = list(item.keys())
            t = str(keys[0]).strip() if keys else ""
        else:
            continue
        # EVERY TRIGGER IS A `keyword:` FORM, WHICHEVER WAY THE METADATA SPELLS IT.
        # Only the dict branch used to append the colon, so a quoted string such as
        # "why does" stayed bare and `_match` -- a substring test -- fired on any
        # sentence containing it: "why does it spend so much time waiting" was routed
        # to ds-core explain, a skill for tracing code, by a question about the
        # tooling. 83 of the 220 triggers were bare, and the short ones ("ios", "hpa",
        # "cdc") also fired inside ordinary words. The documented contract
        # (AGENTS.md's routing table) already lists them as `why does:`, `iOS:`, `dbt:`.
        if t and not t.endswith(":"):
            t += ":"
        if t:
            out.append(t)
    return out


def _load_trigger_map(plugin_root: Path) -> list[tuple[str, str, str]]:
    """Build [(trigger_lower, target, mode, kind)], longest trigger first.

    Longest-first so a specific trigger ('review pr:') wins over a shorter
    prefix of another ('review:'). Derived from the same single source as the
    routing table — packs.yaml modes + mode metadata.yml triggers.

    `kind` is "skill" or "command". A COMMAND TRIGGER names a `ds` command instead of a
    skill, declared under packs.yaml's `command_triggers`. It exists because lifecycle
    work is commands: dissolving ds-project would otherwise have deleted `resume:`,
    `continue:` and `what's next:` along with the prose, when the capability behind them
    is `ds project state` and only the wrapper was going away.
    """
    try:
        import yaml

        from core.config.catalog import content_root

        catalog = content_root(plugin_root)
        if catalog is None:
            return []
        data = yaml.safe_load((catalog / "packs.yaml").read_text(encoding="utf-8")) or {}
    except Exception:
        return []

    canonical = catalog / "canonical"
    entries: list[tuple[str, str, str, str]] = []

    # Commands first in construction order; the longest-first sort below is what actually
    # decides precedence, so declaration order carries no meaning.
    for spec in data.get("command_triggers", []) or []:
        if not isinstance(spec, dict):
            continue
        command = str(spec.get("command") or "").strip()
        if not command:
            continue
        for trig in spec.get("triggers", []) or []:
            if isinstance(trig, str) and trig.strip():
                entries.append((trig.strip().lower(), command, "", "command"))

    if os.environ.get("DREAM_STUDIO_ROUTE_CATALOG_SKILLS") != "1":
        entries.sort(key=lambda e: len(e[0]), reverse=True)
        return entries

    for pack_key, cfg in (data.get("packs", {}) or {}).items():
        if not isinstance(cfg, dict):
            continue
        skill_id = cfg.get("skill", pack_key)
        if not skill_id.startswith("ds-"):
            skill_id = f"ds-{skill_id}"
        skill_path = cfg.get("skill_path")
        base = (catalog / skill_path) if skill_path else (canonical / "skills" / pack_key)
        modes = cfg.get("modes", []) or []
        if modes:
            for mode in modes:
                for trig in _read_triggers(base / "modes" / mode / "metadata.yml") or [f"{mode}:"]:
                    entries.append((trig.lower(), skill_id, mode, "skill"))
        else:
            for trig in _read_triggers(base / "metadata.yml"):
                entries.append((trig.lower(), skill_id, "", "skill"))

    entries.sort(key=lambda e: len(e[0]), reverse=True)
    return entries


#: Blocks the harness relays into a prompt that the user did not write: task and agent
#: notifications, system reminders, earlier hook output, Dream Studio's own blocks.
_RELAYED_TAGS = (
    r"task-notification|system-reminder|agent-message|teammate-message|channel|"
    r"user-prompt-submit-hook|local-command-stdout|local-command-stderr|"
    r"local-command-caveat|bash-stdout|bash-stderr|bash-input|command-message|"
    r"command-name|command-args|dream-studio-[\w-]+"
)
#: The innermost relayed block: no further opening tag of the same name inside it, so
#: removing these until none is left takes nested blocks apart from the inside out.
_RELAYED_BLOCK = re.compile(
    rf"<({_RELAYED_TAGS})\b[^>]*>(?:(?!<\1\b).)*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
#: A relayed block that never closes: everything from its opening tag on is relayed.
_UNTERMINATED_BLOCK = re.compile(rf"<(?:{_RELAYED_TAGS})\b[^>]*>.*\Z", re.IGNORECASE | re.DOTALL)
#: Dream Studio's own onboarding banner (on-first-run), which tells the operator to run
#: `workflow: run studio-onboard` and so read as that trigger when it came back.
_OWN_BANNER = re.compile(
    r"\[dream-studio\] (?:Welcome! Setup is not complete yet\..*?This message will not "
    r"appear again once setup is complete\.|First-run setup detected.*?workflow: studio-onboard)",
    re.IGNORECASE | re.DOTALL,
)


def _user_text(prompt: str) -> str:
    """The part of *prompt* the user wrote: relayed blocks and Dream Studio's own
    banner removed, so a trigger inside an agent report or a reminder never routes."""
    text = prompt
    while True:
        stripped = _RELAYED_BLOCK.sub(" ", text)
        if stripped == text:
            break
        text = stripped
    text = _UNTERMINATED_BLOCK.sub(" ", text)
    return _OWN_BANNER.sub(" ", text)


def _match(
    prompt: str, entries: list[tuple[str, str, str, str]]
) -> tuple[str, str, str, str] | None:
    low = prompt.lower()
    for entry in entries:
        trig = entry[0]
        if trig and trig in low:
            return entry
    return None


def main() -> None:
    """Dispatcher entry point.

    takes no arguments. control/execution/dispatch_tracking.py assigns the
    raw payload to sys.stdin and then calls `mod.main()` with zero arguments for
    every handler it dispatches. This module previously declared
    `main(payload: dict)`, so all 8,767 dispatches between 2026-07-19 and
    2026-09-17 raised TypeError, were swallowed by the dispatcher's blanket
    except, and recorded as status="failed" — a 100% failure rate that never
    surfaced anywhere an operator would look. The routing nudge below, the only
    mechanism that actively pushes the model toward Skill(...), therefore never
    reached a single prompt.
    """
    try:
        raw = sys.stdin.read()
    except Exception:
        return
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except (ValueError, TypeError):
        return
    if not isinstance(payload, dict):
        return
    _route(payload)


def _route(payload: dict) -> None:
    """Emit the routing directive for `payload`. Separated from main() so tests
    can exercise the matching logic directly without going through stdin."""
    if os.environ.get("DS_ROUTING") == "0":
        return
    prompt = _user_text(payload.get("prompt") or "").strip()
    if not prompt:
        return
    entries = _load_trigger_map(_PLUGIN_ROOT)
    if not entries:
        return
    matched = _match(prompt, entries)
    if not matched:
        return
    trig, target, mode, kind = matched
    if kind == "command":
        # A COMMAND, NOT A SKILL. Saying Skill(...) here would name something that does
        # not exist, which is worse than staying silent: the model would go looking.
        directive = (
            f"This request matches the Dream Studio trigger '{trig}'. Run this before "
            f"other work: `{target}`."
        )
    else:
        args = f', args="{mode}"' if mode else ""
        directive = (
            f"This request matches the Dream Studio trigger '{trig}'. Invoke the matching "
            f'skill before other work: Skill(skill="{target}"{args}).'
        )
    print(
        "<dream-studio-routing>\n" + directive + "\n</dream-studio-routing>",
        flush=True,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
