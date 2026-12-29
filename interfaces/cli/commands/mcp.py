"""ds mcp command group — serve the MCP tool projection, manage its bearer token."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from interfaces.cli.cli_utils import _print

SAFE_DEFAULT_HOST = "127.0.0.1"
#: 8788, not 8765: other local MCP tooling commonly binds 8765, so the old default
#: collided on any machine running both (docs/contracts/mcp-server-contract.md).
DEFAULT_PORT = 8788


def register(subcommands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Attach the ``mcp`` subparser tree to *subcommands*."""
    mcp_cmd = subcommands.add_parser(
        "mcp",
        help="MCP server: expose a curated Dream Studio tool surface (reads, and capability-gated writes)",
    )
    mcp_sub = mcp_cmd.add_subparsers(dest="mcp_command", required=True)

    serve_cmd = mcp_sub.add_parser("serve", help="Start the MCP server (Streamable HTTP)")
    serve_cmd.add_argument(
        "--host",
        default=SAFE_DEFAULT_HOST,
        help=f"Bind address (default {SAFE_DEFAULT_HOST}; pass 0.0.0.0 explicitly to expose "
        "beyond localhost)",
    )
    serve_cmd.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Default {DEFAULT_PORT}")

    token_cmd = mcp_sub.add_parser("token", help="Show or rotate the MCP bearer token")
    token_cmd.add_argument(
        "--rotate", action="store_true", help="Generate a new token, invalidating the old one"
    )

    client_cmd = mcp_sub.add_parser(
        "client", help="Manage named, capability-scoped MCP clients (distinct from the root token)"
    )
    client_sub = client_cmd.add_subparsers(dest="mcp_client_command", required=True)

    client_add = client_sub.add_parser("add", help="Issue a new client's token")
    client_add.add_argument("name")
    grant = client_add.add_mutually_exclusive_group(required=True)
    grant.add_argument(
        "--capabilities",
        help="Comma-separated capabilities, e.g. work_order:task_mutate,work_order:close",
    )
    grant.add_argument(
        "--read-only",
        action="store_true",
        help="No capability: the client can call the read-only tools and nothing else",
    )

    client_sub.add_parser("list", help="List clients (never their tokens)")

    client_revoke = client_sub.add_parser("revoke", help="Revoke a client's access")
    client_revoke.add_argument("name")

    client_rotate = client_sub.add_parser(
        "rotate", help="Issue a client a new token, same capabilities"
    )
    client_rotate.add_argument("name")


def dispatch(
    args: argparse.Namespace,
    *,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Dispatch ds mcp {serve,token} commands."""
    del source_root  # tools resolve their own REPO_ROOT; kept for signature parity

    if args.mcp_command == "token":
        from integrations.mcp import auth

        if args.rotate:
            token = auth.rotate_token(dream_studio_home=dream_studio_home)
            return _print({"ok": True, "rotated": True, "token": token})
        token, created = auth.ensure_token(dream_studio_home=dream_studio_home)
        return _print({"ok": True, "created": created, "token": token})

    if args.mcp_command == "client":
        from integrations.mcp import auth

        if args.mcp_client_command == "add":
            if getattr(args, "read_only", False):
                capabilities: list[str] = []
            else:
                capabilities = [c.strip() for c in args.capabilities.split(",") if c.strip()]
                if not capabilities:
                    _print(
                        {
                            "ok": False,
                            "error": "--capabilities names no capability; for a client that "
                            "only reads, pass --read-only",
                        }
                    )
                    return 1
            try:
                token = auth.add_client(
                    args.name, capabilities=capabilities, dream_studio_home=dream_studio_home
                )
            except ValueError as exc:
                _print({"ok": False, "error": str(exc)})
                return 1
            return _print(
                {
                    "ok": True,
                    "name": args.name,
                    "capabilities": sorted(capabilities),
                    "token": token,
                }
            )

        if args.mcp_client_command == "list":
            return _print(
                {"ok": True, "clients": auth.list_clients(dream_studio_home=dream_studio_home)}
            )

        if args.mcp_client_command == "revoke":
            try:
                auth.revoke_client(args.name, dream_studio_home=dream_studio_home)
            except ValueError as exc:
                _print({"ok": False, "error": str(exc)})
                return 1
            return _print({"ok": True, "revoked": args.name})

        if args.mcp_client_command == "rotate":
            try:
                token = auth.rotate_client(args.name, dream_studio_home=dream_studio_home)
            except ValueError as exc:
                _print({"ok": False, "error": str(exc)})
                return 1
            return _print({"ok": True, "name": args.name, "token": token})

        return 1

    if args.mcp_command == "serve":
        import uvicorn

        from integrations.mcp import auth
        from integrations.mcp.app import build_app

        _token, created = auth.ensure_token(dream_studio_home=dream_studio_home)
        if created:
            print(
                "Generated a new MCP bearer token. Run `ds mcp token` on this machine to "
                "read it -- it is never printed by `serve` itself, since a long-running "
                "server's stderr commonly ends up captured in a log (systemd, docker logs, "
                "CI). Clients need `Authorization: Bearer <token>`.",
                file=sys.stderr,
            )
        else:
            print(
                "Dream Studio MCP server. Run `ds mcp token` to read the bearer token "
                "clients need to send as `Authorization: Bearer <token>`.",
                file=sys.stderr,
            )
        if args.host == "0.0.0.0":
            print(
                "[mcp] WARNING: binding to 0.0.0.0 exposes this server to all network "
                "interfaces. Every request still requires the bearer token, but treat this "
                "host like any other network-facing service.",
                file=sys.stderr,
            )
        app = build_app(dream_studio_home=dream_studio_home)
        uvicorn.run(app, host=args.host, port=args.port)
        return 0

    return 1
