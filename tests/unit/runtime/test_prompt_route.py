"""WO-AUTOACT-B — UserPromptSubmit routing handler (on-prompt-route).

When a prompt carries an explicit Dream Studio trigger, the handler injects a
<dream-studio-routing> block naming the Skill to invoke. When it doesn't, the
handler stays silent. Triggers are derived from packs.yaml + mode metadata.yml,
longest-first so a specific trigger wins over a shorter prefix of another.
"""

from __future__ import annotations

import importlib.util
import inspect
import io
import json
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
_HANDLER = REPO / "runtime" / "hooks" / "meta" / "on-prompt-route.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("on_prompt_route_under_test", _HANDLER)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


route = _load_module()


@pytest.fixture(autouse=True)
def route_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise routing against a supplied catalog, not bundled Studio content."""
    root = tmp_path / "catalog"
    packs = {
        "command_triggers": [{"command": "ds project state", "triggers": ["resume:"]}],
        "packs": {
            "core": {"skill": "ds-core", "modes": ["explain"]},
            "code-health": {"skill": "ds-code-health", "modes": ["debug"]},
            "infra": {"skill": "ds-infra", "modes": ["terraform"]},
            "apps": {"skill": "ds-apps", "modes": ["mobile"]},
        },
    }
    (root / "canonical" / "skills").mkdir(parents=True)
    (root / "packs.yaml").write_text(yaml.safe_dump(packs), encoding="utf-8")
    for pack, mode, triggers in (
        ("core", "explain", ["explain:", "why does:"]),
        ("code-health", "debug", ["debug:"]),
        ("infra", "terraform", ["terraform:"]),
        ("apps", "mobile", ["iOS:"]),
    ):
        metadata = root / "canonical" / "skills" / pack / "modes" / mode / "metadata.yml"
        metadata.parent.mkdir(parents=True)
        metadata.write_text(yaml.safe_dump({"triggers": triggers}), encoding="utf-8")
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(root))
    monkeypatch.setenv("DREAM_STUDIO_ROUTE_CATALOG_SKILLS", "1")
    monkeypatch.setattr(route, "_PLUGIN_ROOT", root)


def test_catalog_presence_does_not_route_unselected_skills(monkeypatch):
    monkeypatch.delenv("DREAM_STUDIO_ROUTE_CATALOG_SKILLS", raising=False)
    entries = route._load_trigger_map(REPO)
    assert route._match("debug: my test keeps failing", entries) is None
    command = route._match("resume: where was I", entries)
    assert command is not None and command[3] == "command"


def test_trigger_map_is_populated_and_longest_first():
    entries = route._load_trigger_map(REPO)
    assert entries, "expected a non-empty trigger map from packs.yaml"
    lengths = [len(entry[0]) for entry in entries]
    assert lengths == sorted(lengths, reverse=True), "entries must be longest-trigger-first"


def test_matches_known_triggers_to_the_right_skill():
    entries = route._load_trigger_map(REPO)

    m = route._match("debug: my test keeps failing", entries)
    assert m is not None and m[1] == "ds-code-health", m

    # `resume:` reaches a COMMAND, not a skill. The ds-project pack was dissolved --
    # every operation it narrated was already a `ds project ...` command -- and the
    # eleven phrases that used to reach its resume mode now reach `ds project state`
    # through a command trigger declared in packs.yaml.
    m2 = route._match("resume: where was I", entries)
    assert m2 is not None, "resume: routed nowhere"
    assert m2[1] == "ds project state", m2
    assert m2[3] == "command", m2


def test_no_match_for_a_plain_prompt():
    entries = route._load_trigger_map(REPO)
    assert route._match("please refactor this small function for me", entries) is None


def test_route_emits_routing_block_on_trigger(monkeypatch, capsys):
    monkeypatch.setattr(route, "_PLUGIN_ROOT", REPO)
    route._route({"prompt": "resume: pick up where I left off"})
    out = capsys.readouterr().out
    assert "<dream-studio-routing>" in out
    # A command directive, not a Skill() call. Naming a skill that no longer exists would
    # be worse than silence: the model would go looking for it.
    assert "ds project state" in out
    assert "Skill(skill=" not in out


def test_route_stays_silent_without_trigger(monkeypatch, capsys):
    monkeypatch.setattr(route, "_PLUGIN_ROOT", REPO)
    route._route({"prompt": "just a normal request with no trigger at all"})
    assert capsys.readouterr().out.strip() == ""


# ---------------------------------------------------------------------------
# The regression that mattered.
#
# The tests above used to call route.main({...}) directly. The production
# dispatcher (control/execution/dispatch_tracking.py) assigns the payload to
# sys.stdin and calls mod.main() with ZERO arguments. Because main() declared a
# required `payload` parameter, every real dispatch raised TypeError — 8,767
# out of 8,767 between 2026-07-19 and 2026-09-17 — while these unit tests
# stayed green, because they never used the calling convention that production
# uses. The tests below exercise that convention.
# ---------------------------------------------------------------------------


def test_main_takes_no_arguments():
    """The dispatcher calls mod.main() with no args; main must accept that."""
    sig = inspect.signature(route.main)
    required = [
        p
        for p in sig.parameters.values()
        if p.default is inspect.Parameter.empty
        and p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    assert not required, (
        f"main() must take no required arguments — dispatch_tracking.py calls "
        f"mod.main() with zero args. Found required: {[p.name for p in required]}"
    )


def test_main_reads_the_payload_from_stdin_like_the_dispatcher_does(monkeypatch, capsys):
    """End-to-end through the real convention: set sys.stdin, then main()."""
    monkeypatch.setattr(route, "_PLUGIN_ROOT", REPO)
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps({"prompt": "resume: pick up where I left off"}))
    )
    route.main()
    out = capsys.readouterr().out
    assert (
        "<dream-studio-routing>" in out
    ), "main() produced no routing block when driven the way production drives it"
    assert "ds project state" in out


@pytest.mark.parametrize("raw", ["", "   ", "not json at all", "[1, 2, 3]", "null"], ids=repr)
def test_main_survives_a_malformed_payload(monkeypatch, capsys, raw):
    """A hook that raises is swallowed and recorded as failed — so don't raise."""
    monkeypatch.setattr(route, "_PLUGIN_ROOT", REPO)
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    route.main()
    assert capsys.readouterr().out.strip() == ""


# --- only the user's own words route ------------------------------------------------

_BANNER = (
    "\n[dream-studio] Welcome! Setup is not complete yet.\n\n"
    "To finish onboarding correctly:\n\n"
    "  1. Close this session\n"
    "  2. Open a NEW Claude Code session\n"
    "  3. Run: workflow: run studio-onboard\n\n"
    "This message will not appear again once setup is complete.\n"
)


def _routed(prompt: str, capsys) -> str:
    route._route({"prompt": prompt})
    return capsys.readouterr().out


@pytest.mark.parametrize(
    "relayed",
    [
        "<task-notification>\n<summary>review: the agent finished; changelog updated</summary>\n"
        "</task-notification>",
        "<system-reminder>workflow: run studio-onboard</system-reminder>",
        '<agent-message from="seat">review: PR 12 looks fine</agent-message>',
        _BANNER,
    ],
)
def test_text_the_user_did_not_write_never_routes(relayed, capsys, monkeypatch):
    """The routing hook injected `<dream-studio-routing> ... 'workflow:'` because the
    onboarding banner says `workflow: run studio-onboard`, and matched `review:` and
    `changelog` inside harness-relayed agent reports and task notifications."""
    monkeypatch.delenv("DS_ROUTING", raising=False)
    assert _routed(relayed, capsys) == ""
    assert _routed(f"thanks, carry on\n{relayed}", capsys) == ""


def test_the_users_own_trigger_still_routes_beside_relayed_text(capsys, monkeypatch):
    monkeypatch.delenv("DS_ROUTING", raising=False)
    out = _routed(
        "<system-reminder>workflow: run studio-onboard</system-reminder>\ndebug: my test fails",
        capsys,
    )
    assert "ds-code-health" in out, out


@pytest.mark.parametrize(
    "relayed",
    [
        '<channel source="x">review: please</channel>',
        "<bash-stdout>workflow: ran</bash-stdout>",
        "<local-command-caveat>review: generated</local-command-caveat>",
        "<system-reminder>review: never closed",
        "<task-notification>outer <task-notification>review: inner</task-notification>"
        " changelog after</task-notification>",
    ],
)
def test_more_relayed_shapes_never_route(relayed, capsys, monkeypatch):
    monkeypatch.delenv("DS_ROUTING", raising=False)
    assert _routed(relayed, capsys) == ""


# --- a trigger is a `keyword:`, never a bare phrase ----------------------------------


def test_every_trigger_in_the_map_is_a_colon_form():
    """The guard for the unknown next case, not only the four phrases that surfaced it.

    83 of 220 triggers were bare because only the unquoted-YAML branch of
    `_read_triggers` appended the colon. A bare trigger is a substring test against
    English, so each one is a standing false positive. Any metadata.yml that adds a
    quoted trigger without a colon must still come out of the loader with one.
    """
    bare = [e[0] for e in route._load_trigger_map(REPO) if not e[0].endswith(":")]
    assert bare == [], f"bare (colon-less) triggers would match ordinary prose: {bare}"


@pytest.mark.parametrize(
    "conversation",
    [
        # The prompt that was misrouted: a question about hooks, sent to the code-explainer.
        "why is the routing wrong. why does it spend so much time waiting after response",
        "how does this work",
        "can you walk me through what happened",
        "what is this doing to my startup time",
        # Short bare triggers matched inside unrelated words.
        "the studios and the curious radios",
        "what is the cdc doing here",
        "update the readme and the changelog",
    ],
)
def test_ordinary_prose_never_routes(conversation, capsys, monkeypatch):
    monkeypatch.delenv("DS_ROUTING", raising=False)
    assert _routed(conversation, capsys) == ""


@pytest.mark.parametrize(
    ("prompt", "skill"),
    [
        ("explain: how the stop hook works", "ds-core"),
        ("why does: the dispatcher hang", "ds-core"),
        ("terraform: design a remote state layout", "ds-infra"),
        ("iOS: build a settings screen", "ds-apps"),
    ],
)
def test_the_colon_form_of_a_formerly_bare_trigger_still_routes(prompt, skill, capsys, monkeypatch):
    monkeypatch.delenv("DS_ROUTING", raising=False)
    out = _routed(prompt, capsys)
    assert skill in out, out
