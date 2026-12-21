"""Command line for ai-bridge.

python -m ai_bridge                      serve over stdio (what MCP clients launch)
python -m ai_bridge serve-http           serve streamable HTTP on 127.0.0.1 with bearer tokens
python -m ai_bridge index [--project P]  index the configured knowledge bases
python -m ai_bridge token create --agent muse [--label L]
python -m ai_bridge token list | token revoke --id N
python -m ai_bridge status | audit | asks
python -m ai_bridge init-config          write a starter config.toml if none exists
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from importlib import resources

from mcp.server.transport_security import TransportSecuritySettings

from .config import UNIDENTIFIED, load_settings, normalise_agent
from .handoff import local
from .kb import index_all
from .server import create_server
from .store import Store


def _print(data) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


def cmd_serve(args, settings, store) -> int:
    if settings.agent == UNIDENTIFIED:
        print(
            "ai-bridge: BRIDGE_AGENT is not set; this client will appear as 'unidentified'.",
            file=sys.stderr,
        )
    if settings.auto_index and settings.projects:
        try:
            index_all(store, settings, wait=False)
        except Exception as exc:  # indexing must never stop the server from starting
            print(f"ai-bridge: auto index failed: {exc!r}", file=sys.stderr)
    server = create_server(settings, store, "stdio")
    server.run()
    return 0


def cmd_serve_http(args, settings, store) -> int:
    base_url = f"http://{args.host}:{args.port}"
    server = create_server(settings, store, "http", http_base_url=base_url)
    hosts = [f"{args.host}:{args.port}"]
    origins = [base_url]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )
    if not store.list_tokens():
        print(
            "ai-bridge: no tokens yet. Create one with: python -m ai_bridge token create --agent muse",
            file=sys.stderr,
        )
    asyncio.run(
        server.run_streamable_http_async(
            host=args.host, port=args.port, transport_security=security
        )
    )
    return 0


def cmd_index(args, settings, store) -> int:
    if args.project and args.project not in settings.projects:
        print(
            f"unknown project {args.project!r}; configured: {', '.join(settings.projects) or 'none'}",
            file=sys.stderr,
        )
        return 2
    if not settings.projects:
        print(
            f"no projects in {settings.config_path}; run init-config and edit it",
            file=sys.stderr,
        )
        return 2
    reports = index_all(store, settings, args.project, wait=True)
    _print([r.__dict__ for r in reports or []])
    return 0


def cmd_token(args, settings, store) -> int:
    if args.action == "create":
        agent = normalise_agent(args.agent)
        if agent == UNIDENTIFIED or agent not in settings.agents:
            print(
                f"unknown agent {args.agent!r}; known: {', '.join(sorted(settings.agents))}",
                file=sys.stderr,
            )
            return 2
        token_id, token = store.create_token(agent, args.label or "")
        print(
            f"token id {token_id} for {agent}. Shown once, store it in a password manager or an env var:",
            file=sys.stderr,
        )
        print(token)
        return 0
    if args.action == "list":
        _print(store.list_tokens())
        return 0
    if args.action == "revoke":
        ok = store.revoke_token(args.id)
        print("revoked" if ok else "no active token with that id")
        return 0 if ok else 1
    return 2


def cmd_status(args, settings, store) -> int:
    _print(
        {
            "home": str(settings.home),
            "db": str(settings.db_path),
            "config": str(settings.config_path),
            "config_exists": settings.config_path.is_file(),
            "agent_env": settings.agent,
            "agents_seen": store.list_agents(),
            "projects": {
                name: [str(r) for r in spec.roots]
                for name, spec in settings.projects.items()
            },
            "indexed": store.project_counts("confidential"),
            "notes": store.list_notes("confidential", limit=1)["total"],
            "tokens": [
                {k: t[k] for k in ("id", "agent", "label", "revoked_at")}
                for t in store.list_tokens()
            ],
            "live_asks_enabled": settings.ask.enabled,
        }
    )
    return 0


def cmd_audit(args, settings, store) -> int:
    _print(store.list_audit(args.limit, args.agent))
    return 0


def cmd_asks(args, settings, store) -> int:
    _print(store.list_asks(args.limit))
    return 0


def cmd_init_config(args, settings, store) -> int:
    target = settings.config_path
    if target.exists():
        print(f"{target} already exists. Left unchanged.")
        return 0
    sample = (
        resources.files("ai_bridge")
        .joinpath("config.sample.toml")
        .read_text(encoding="utf-8")
    )
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8") as handle:
        handle.write(sample)
    print(f"wrote {target}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ai-bridge", description="Local MCP bridge shared by several AI clients."
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="serve over stdio (default)")
    http = sub.add_parser("serve-http", help="serve streamable HTTP with bearer tokens")
    http.add_argument("--host", default="127.0.0.1")
    http.add_argument("--port", type=int, required=True)
    idx = sub.add_parser("index", help="index the configured knowledge bases")
    idx.add_argument("--project")
    tok = sub.add_parser("token", help="manage HTTP bearer tokens")
    tok.add_argument("action", choices=["create", "list", "revoke"])
    tok.add_argument("--agent")
    tok.add_argument("--label")
    tok.add_argument("--id", type=int)
    sub.add_parser("status", help="show state")
    aud = sub.add_parser("audit", help="show recent tool calls")
    aud.add_argument("--limit", type=int, default=50)
    aud.add_argument("--agent")
    asks = sub.add_parser("asks", help="show recent live asks")
    asks.add_argument("--limit", type=int, default=20)
    sub.add_parser("init-config", help="write a starter config.toml if absent")
    sub.add_parser("viewer", help="open the owner-only, read-only local viewer")
    client = sub.add_parser(
        "client", help="print a stdio MCP client entry without installing it"
    )
    client.add_argument("--agent", required=True)
    args = parser.parse_args(argv)

    os.umask(0o077)
    settings = load_settings()
    if args.command == "viewer":
        from .viewer import run_viewer

        return run_viewer(settings) or 0
    if args.command == "client":
        if args.agent not in settings.agents:
            parser.error("choose an agent from " + ", ".join(sorted(settings.agents)))
        env = {"BRIDGE_AGENT": args.agent, "BRIDGE_HOME": str(settings.home.absolute())}
        for key, path in (
            ("BRIDGE_CONFIG", settings.config_path),
            ("BRIDGE_DB", settings.db_path),
        ):
            if key in os.environ:
                env[key] = str(path.absolute())
        _print(
            {
                "mcpServers": {
                    "bridge": {
                        "command": sys.executable,
                        "args": ["-I", "-m", "ai_bridge", "serve"],
                        "env": env,
                    }
                }
            }
        )
        return 0
    if args.command == "serve-http" and local(settings):
        print("Local-only bridge: HTTP is disabled.", file=sys.stderr)
        return 2
    if args.command == "serve-http" and (
        args.host != "127.0.0.1" or not 1 <= args.port <= 65535
    ):
        print("serve-http requires IPv4 loopback and a valid port", file=sys.stderr)
        return 2
    store = Store(settings.db_path)
    handlers = {
        None: cmd_serve,
        "serve": cmd_serve,
        "serve-http": cmd_serve_http,
        "index": cmd_index,
        "token": cmd_token,
        "status": cmd_status,
        "audit": cmd_audit,
        "asks": cmd_asks,
        "init-config": cmd_init_config,
    }
    try:
        return handlers[args.command](args, settings, store)
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
