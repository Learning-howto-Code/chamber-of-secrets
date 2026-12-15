"""CLI: `python -m mcp_proxy serve|list|ask|token|memory|install|connect`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import secrets
import sys
from pathlib import Path

from .config import load_config
from .discovery import discover


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,  # stdout belongs to the MCP stdio transport
    )
    for noisy in ("httpx", "httpcore", "mcp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


async def _list(cfg: dict) -> None:
    from .policy import Policy
    from .upstream import UpstreamPool

    policy = Policy(cfg)
    specs = discover(cfg)
    async with UpstreamPool(specs, connect_timeout=float(cfg["worker"]["connect_timeout"])) as pool:
        for spec in specs:
            up = pool.upstreams[spec.name]
            allowed = sum(policy.tool_allowed(spec.name, t.name, t.destructive_hint) for t in up.tools)
            print(f"{spec.name:<22} {up.status:<6} {policy.privacy(spec.name):<8} "
                  f"tools {allowed}/{len(up.tools)} enabled   <- {spec.source}")
            if up.error:
                print(f"    error: {up.error}")


async def _ask(cfg: dict, request: str, server: str | None) -> None:
    from .server import Proxy

    proxy = Proxy(cfg)
    async with proxy.pool:
        print(await proxy.forward(request, server))


async def _memory_async(cfg: dict, args: argparse.Namespace) -> str:
    from .memory import Memory

    memory = Memory(cfg)
    if args.memory_cmd == "post":
        text = args.text if args.text != "-" else sys.stdin.read()
        return await memory.post(text, source=args.source, wait=not args.no_wait)
    if args.memory_cmd == "recall":
        return await memory.recall(args.query)
    if args.memory_cmd == "process":
        results = await memory.process_inbox()
        left = len(memory.library.inbox())
        lines = [r.summary() for r in results] or ["No posts were filed."]
        if left:
            lines.append(f"{left} post(s) still in the inbox (is the librarian model running?).")
        return "\n".join(lines)
    raise ValueError(args.memory_cmd)


def _memory(cfg: dict, args: argparse.Namespace) -> None:
    from .memory import Library
    from .memory.sync import SyncError, init_repo, sync

    library = Library(cfg["memory"]["path"])
    try:
        if args.memory_cmd == "init":
            print(init_repo(library, cfg, remote_url=args.remote))
        elif args.memory_cmd == "sync":
            library.ensure()
            print(sync(library, cfg, push=not args.no_push))
        elif args.memory_cmd == "read":
            library.ensure()
            print(library.read_text(args.path or ""))
        elif args.memory_cmd == "status":
            library.ensure()
            docs = library.load_all()
            print(f"library: {library.root}")
            print(f"files:   {len(docs)} ({sum(len(d.entries) for d in docs)} facts)")
            print(f"inbox:   {len(library.inbox())} waiting, "
                  f"{len(list((library.root / '_inbox' / 'failed').glob('*.md')))} failed")
            print(f"git:     {'yes' if (library.root / '.git').exists() else 'no (run: memory init --remote <url>)'}")
        else:
            print(asyncio.run(_memory_async(cfg, args)))
    except (SyncError, ValueError, TimeoutError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="mcp-proxy")
    parser.add_argument("--config", type=Path, help="config file (default ~/.config/mcp-proxy/config.yaml)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    serve = sub.add_parser("serve", help="run the proxy MCP server")
    mode = serve.add_mutually_exclusive_group()
    mode.add_argument("--http", action="store_true", help="streamable HTTP (default)")
    mode.add_argument("--stdio", action="store_true", help="stdio, for local MCP clients")
    serve.add_argument("--no-auth", action="store_true", help="HTTP without bearer token (localhost only)")
    serve.add_argument("--memory-only", action="store_true",
                       help="serve only the memory tools, with no MCP discovery or forward (for the Pi)")

    sub.add_parser("relay", help="run the always-on relay in front of the Mac proxy (e.g. on a Raspberry Pi)")
    sub.add_parser("list", help="show discovered servers, status and routing")
    tok = sub.add_parser("token", help="print the HTTP bearer token (creates one if missing)")
    which = tok.add_mutually_exclusive_group()
    which.add_argument("--relay", action="store_true", help="the relay's token for cloud agents, not this server's")
    which.add_argument("--webhook", action="store_true",
                       help="the secret the relay signs its Mac-online webhooks with (for your receivers)")

    from .installer import MODE_NAMES

    inst = sub.add_parser("install", help="guided setup: keys, config, background services and Tailscale")
    inst.add_argument("--mode", choices=MODE_NAMES, help="what this machine runs (asked if left out)")
    inst.add_argument("-y", "--yes", action="store_true",
                      help="take every default without asking; secrets come from HCAI_KEY, "
                           "MCP_PROXY_UPSTREAM_TOKEN (the Mac's token, for the relay) and RELAY_UPSTREAM_URL")
    inst.add_argument("--no-tailscale", action="store_true", help="leave Tailscale alone")
    inst.add_argument("--uninstall", action="store_true",
                      help="stop and remove the background services (keeps config, keys and the library)")
    conn = sub.add_parser("connect", help="print the URL, bearer token and MCP config for your agents")
    conn.add_argument("--copy", action="store_true", help="also put the token on the clipboard")

    ask = sub.add_parser("ask", help="run one request through the worker and print the result")
    ask.add_argument("request")
    ask.add_argument("--server", help="skip routing; comma-separated server names")

    mem = sub.add_parser("memory", help="shared memory library")
    msub = mem.add_subparsers(dest="memory_cmd", required=True)
    m_init = msub.add_parser("init", help="create the library and its git repo")
    m_init.add_argument("--remote", help="private git remote URL to push snapshots to")
    m_post = msub.add_parser("post", help="give the librarian something to file ('-' reads stdin)")
    m_post.add_argument("text")
    m_post.add_argument("--source", default="cli")
    m_post.add_argument("--no-wait", action="store_true", help="only queue it; the running server files it")
    m_recall = msub.add_parser("recall", help="look something up")
    m_recall.add_argument("query")
    m_read = msub.add_parser("read", help="print the index, or one file")
    m_read.add_argument("path", nargs="?")
    msub.add_parser("process", help="file every post waiting in the inbox")
    m_sync = msub.add_parser("sync", help="commit a snapshot and push it (run nightly)")
    m_sync.add_argument("--no-push", action="store_true")
    msub.add_parser("status", help="library location, size, inbox and git state")

    args = parser.parse_args(argv)
    # Everything this process creates (tokens, relay.db, library files, logs, temp files) is owner-only.
    os.umask(0o077)
    _setup_logging(args.verbose)
    if args.cmd in ("install", "connect"):
        from . import installer

        if not args.verbose:  # the wizard says what it does; keep library log lines out of its way
            logging.getLogger().setLevel(logging.ERROR)
        if args.cmd == "install":
            installer.main(args)
        else:
            installer.connect(args.config, copy=args.copy)
        return
    cfg = load_config(args.config)

    if args.cmd == "relay":
        from .relay import Relay, RelayTokenError, relay_tokens

        if not cfg["relay"].get("upstream_url"):
            parser.error("set relay.upstream_url (the Mac proxy's tailnet URL) in the config file first")
        try:
            inbound, _ = relay_tokens(cfg)
        except RelayTokenError as exc:
            parser.error(str(exc))
        asyncio.run(Relay(cfg).serve_http(inbound))
    elif args.cmd == "list":
        asyncio.run(_list(cfg))
    elif args.cmd == "ask":
        asyncio.run(_ask(cfg, args.request, args.server))
    elif args.cmd == "memory":
        _memory(cfg, args)
    elif args.cmd == "token":
        if args.webhook:
            from .notify import webhook_secret

            print(webhook_secret(cfg["relay"]["notify"]))
        elif args.relay:
            from .relay import RelayTokenError, relay_tokens

            try:
                print(relay_tokens(cfg)[0])
            except RelayTokenError as exc:
                parser.error(str(exc))
        else:
            from .server import ensure_token

            print(ensure_token(cfg))
    elif args.cmd == "serve":
        from .server import MemoryServer, Proxy, ensure_token

        proxy = MemoryServer(cfg) if args.memory_only else Proxy(cfg)
        if args.stdio:
            asyncio.run(proxy.serve_stdio())
        else:
            if args.no_auth and cfg["server"]["host"] not in ("127.0.0.1", "localhost", "::1"):
                parser.error("--no-auth is only allowed when binding to localhost")
            token = None if args.no_auth else ensure_token(cfg)
            if token and args.memory_only:
                from .relay import upstream_token

                mac = upstream_token(cfg)
                if mac and secrets.compare_digest(token, mac):
                    parser.error(
                        f"the memory server's token ({cfg['auth'].get('token_env')}) is the Mac proxy's token. Give "
                        "the library its own: remove that variable from ~/.config/mcp-proxy/.env and the server "
                        "creates one in auth.token_file (print it with: mcp-proxy token).")
            asyncio.run(proxy.serve_http(token))


if __name__ == "__main__":
    main()
