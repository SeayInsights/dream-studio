"""Dream Studio command phrases, independent of optional agent and skill packs."""

from __future__ import annotations

COMMAND_TRIGGERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "ds project state",
        (
            "resume:",
            "pick up:",
            "get back to:",
            "what's next:",
            "what's active:",
            "start project:",
            "start building:",
            "continue:",
            "where was I:",
            "what am I working on:",
            "what should I do:",
        ),
    ),
)


def command_routing_table() -> str:
    """Render the command routes shared by Studio's operator projections."""
    rows = [f"| `{command}` | {', '.join(triggers)} |" for command, triggers in COMMAND_TRIGGERS]
    return (
        "### Command Routing\n\n"
        "These keywords reach a `ds` command. Run the command directly.\n\n"
        "| Command | Keywords |\n"
        "|---------|----------|\n" + "\n".join(rows) + "\n"
    )
