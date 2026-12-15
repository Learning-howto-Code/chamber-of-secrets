"""The proxy's own MCP server: one `forward` tool, served over stdio or bearer-protected HTTP."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import os
import secrets
import shutil
import subprocess
import sys
import time
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from .config import keychain_secret, resolve_secret
from .discovery import discover
from .llm import PROVIDER_LABELS, build_backends, remote_provider
from .memory import Memory
from .policy import Policy
from .screen import build_screener
from .upstream import UpstreamPool
from .worker import ForwardResult, Worker

log = logging.getLogger(__name__)

_UNSET: Any = object()

REFRESH_SECONDS = 600
TICK_SECONDS = 15
WAKE_GAP_SECONDS = 30  # wall clock moved this much more than the monotonic clock: the Mac slept

FORWARD_INTRO = """Run a task on the user's Mac using its local MCP tools. Describe what you want in plain language \
(e.g. "what song is playing on Spotify", "list my calendar events tomorrow"). A worker model on the Mac picks and \
calls the tools, then returns its answer plus the raw tool outputs. Optionally pass `server` (a name below, or \
several comma-separated) to skip routing. Private servers run only on a local model: their tools and tool output \
never leave the Mac. Every request's text is first sent to {screen_provider} to be screened for prompt injection; requests \
that look like injection (rule overrides, authority claims, sending data to third parties) are refused. Tools marked \
(disabled) are blocked by the proxy's policy. Once a private server's output has been read, only look-up tools stay \
available for the rest of that request. Contact details in private message output are redacted.

Available servers and tools:"""


def build_description(pool: UpstreamPool, policy: Policy, screen_provider: str = "Hack Club AI") -> str:
    lines = [FORWARD_INTRO.format(screen_provider=screen_provider)]
    for name, up in pool.upstreams.items():
        state = "" if up.status == "up" else f", {up.status}"
        lines.append(f"\n[{name}] ({policy.privacy(name)}{state})")
        if not up.tools:
            lines.append(f"  (no tools: {up.error or 'not connected'})")
        for t in up.tools:
            flag = "" if policy.tool_allowed(name, t.name, t.destructive_hint) else " (disabled)"
            summary = f" — {t.summary}" if t.summary else ""
            lines.append(f"  - {t.name}{flag}{summary}")
    return "\n".join(lines)


class Proxy:
    def __init__(
        self,
        cfg: dict[str, Any],
        pool: UpstreamPool | None = None,
        backends: Any = None,
        screener: Any = _UNSET,
        memory: Any = _UNSET,
    ):
        self.cfg = cfg
        self.policy = Policy(cfg)
        if pool is None:
            pool = UpstreamPool(
                discover(cfg),
                connect_timeout=float(cfg["worker"].get("connect_timeout", 45)),
                extra_path=cfg["discovery"].get("extra_path"),
            )
        self.pool = pool
        local, remote = backends if backends is not None else build_backends(cfg)
        if screener is _UNSET:
            screener = build_screener(cfg)
        # Named in the forward description, so agents know where request text goes.
        name = getattr(getattr(screener, "backend", None), "name", "").split("-", 1)[0]
        self.screen_provider = (PROVIDER_LABELS[name] if name in PROVIDER_LABELS
                                else remote_provider(cfg, (cfg.get("screening") or {}).get("provider")).label)
        self.worker = Worker(pool, self.policy, local, remote, cfg, screener=screener)
        self.keep_awake = KeepAwake()
        if memory is _UNSET:
            memory = Memory(cfg) if (cfg.get("memory") or {}).get("enabled", True) else None
        self.memory: Memory | None = memory
        instructions = "Use the `forward` tool to act on the user's Mac (music, messages, calendar, printer, ...)."
        if self.memory:
            instructions += (
                " Use `memory_recall` to look up what the user has told any of their agents, and `memory_post` to"
                " save lasting facts (traits, preferences, people, plans, project status) for other agents."
            )
        self.mcp = MCPServer(cfg["server"].get("name", "mcp-proxy"), instructions=instructions)
        self._registered = False
        self._memory_registered = False

    async def forward(self, request: str, server: str | None = None, read_only: bool = False) -> str:
        """Forward a natural-language task to the worker model on the Mac."""
        wcfg = self.cfg["worker"]
        limit = float(wcfg.get("request_timeout", 240))
        with self.keep_awake:
            try:
                result = await asyncio.wait_for(
                    self.worker.run(request, server_hint=server, read_only=read_only), timeout=limit
                )
            except asyncio.TimeoutError:
                log.warning("forward timed out after %.0fs", limit)
                result = ForwardResult(
                    answer=f"The request did not finish within {limit:.0f}s and was stopped. "
                    "Some tool calls may have run. Try a smaller request or pass `server`.",
                    backend="none", model="-", servers=[],
                )
        return result.render(per_call=wcfg["max_output_chars_per_call"], total=wcfg["max_output_chars_total"])

    def register(self) -> None:
        if self._registered:
            with contextlib.suppress(Exception):
                self.mcp.remove_tool("forward")
        self.mcp.add_tool(self.forward, name="forward", description=build_description(self.pool, self.policy, self.screen_provider))
        self._registered = True
        if self.memory and not self._memory_registered:
            self.memory.register(self.mcp)
            self._memory_registered = True

    def start_background(self) -> list[asyncio.Task]:
        tasks = [asyncio.create_task(self.refresh_forever())]
        if self.memory:
            self.memory.library.ensure()
            tasks.append(asyncio.create_task(self.memory.run_forever()))
        return tasks

    async def reconnect_down(self, force: bool = False) -> None:
        await asyncio.gather(
            *(up.connect(force=force) for up in self.pool.upstreams.values() if up.status != "up"),
            return_exceptions=True,
        )
        self.register()

    async def refresh_forever(self) -> None:
        """Retry down servers every REFRESH_SECONDS, and right away after the Mac wakes from sleep."""
        last_wall, last_mono, last_refresh = time.time(), time.monotonic(), time.monotonic()
        while True:
            await asyncio.sleep(TICK_SECONDS)
            wall, mono = time.time(), time.monotonic()
            slept = (wall - last_wall) - (mono - last_mono)
            last_wall, last_mono = wall, mono
            if slept > WAKE_GAP_SECONDS:
                log.info("woke after ~%.0fs asleep; checking servers", slept)
                await asyncio.gather(*(up.ping() for up in self.pool.upstreams.values()), return_exceptions=True)
                await self.reconnect_down(force=True)
                last_refresh = mono
            elif mono - last_refresh >= REFRESH_SECONDS:
                await self.reconnect_down()
                last_refresh = mono

    async def serve_stdio(self) -> None:
        async with self.pool:
            self.register()
            tasks = self.start_background()
            try:
                await self.mcp.run_stdio_async()
            finally:
                for t in tasks:
                    t.cancel()

    async def serve_http(self, token: str | None) -> None:
        async with self.pool:
            self.register()
            await _serve_http(self.mcp, self.cfg, token, self.start_background)


MEMORY_INSTRUCTIONS = (
    "The user's shared memory library. Use `memory_recall` to look up what the user has told any of their agents,"
    " `memory_read` to browse it, and `memory_post` to save lasting facts (traits, preferences, people, plans,"
    " project status) for other agents."
)


class MemoryServer:
    """Only the memory tools: no MCP discovery, no `forward`, no Ollama. This is what runs on the Pi."""

    def __init__(self, cfg: dict[str, Any], memory: Memory | None = None):
        self.cfg = cfg
        self.memory = memory if memory is not None else Memory(cfg)
        self.mcp = MCPServer(cfg["server"].get("name", "mcp-proxy"), instructions=MEMORY_INSTRUCTIONS)
        self.memory.register(self.mcp)

    def start_background(self) -> list[asyncio.Task]:
        self.memory.library.ensure()
        return [asyncio.create_task(self.memory.run_forever())]

    async def serve_stdio(self) -> None:
        tasks = self.start_background()
        try:
            await self.mcp.run_stdio_async()
        finally:
            for t in tasks:
                t.cancel()

    async def serve_http(self, token: str | None) -> None:
        await _serve_http(self.mcp, self.cfg, token, self.start_background)


def build_http_app(mcp: MCPServer, cfg: dict[str, Any], token: str | None, path: str | None = None) -> Any:
    """The MCP app behind HostGuard (DNS rebinding), then BearerAuth and RateLimit when there is a token.

    The rate limit sits inside auth, so requests without the token cannot use up the budget."""
    scfg = cfg["server"]
    app = mcp.streamable_http_app(
        streamable_http_path=path or scfg["path"],
        host=scfg["host"],
        max_request_body_size=int(scfg.get("max_body_bytes") or 1024 * 1024),
        # Host and Origin are checked by HostGuard instead, which understands wildcards such as *.ts.net.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    if token:
        app = BearerAuth(RateLimit(app, int(scfg.get("rate_limit_per_minute") or 0)), token)
    return HostGuard(app, allowed_hosts(cfg, local_only=not token))


async def _serve_http(mcp: MCPServer, cfg: dict[str, Any], token: str | None, start_background: Any) -> None:
    import uvicorn

    scfg = cfg["server"]
    config = uvicorn.Config(build_http_app(mcp, cfg, token), host=scfg["host"], port=int(scfg["port"]),
                            log_level="info")
    tasks = start_background()
    try:
        await uvicorn.Server(config).serve()
    finally:
        for t in tasks:
            t.cancel()


class KeepAwake:
    """Hold a `caffeinate -i` assertion while any request runs, so idle sleep can't cut one off."""

    def __init__(self) -> None:
        self.active = 0
        self.proc: subprocess.Popen[bytes] | None = None
        self.enabled = sys.platform == "darwin" and shutil.which("caffeinate") is not None

    def __enter__(self) -> "KeepAwake":
        self.active += 1
        if self.enabled and self.proc is None:
            try:
                self.proc = subprocess.Popen(["caffeinate", "-i"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError as exc:
                log.warning("caffeinate failed: %s", exc)
                self.enabled = False
        return self

    def __exit__(self, *exc: Any) -> None:
        self.active -= 1
        if self.active == 0 and self.proc is not None:
            self.proc.terminate()
            with contextlib.suppress(Exception):
                self.proc.wait(timeout=2)
            self.proc = None


LOCAL_HOST_NAMES = ["127.0.0.1", "localhost", "[::1]", "::1"]


def allowed_hosts(cfg: dict[str, Any], local_only: bool = False) -> list[str]:
    """Host names the HTTP server answers to. Without a token (--no-auth) only localhost, whatever the config."""
    if local_only:
        return list(LOCAL_HOST_NAMES)
    extra = (cfg.get("server") or {}).get("allowed_hosts") or []
    return list(LOCAL_HOST_NAMES) + [str(h).lower() for h in extra]


def _host_name(value: str) -> str:
    """"Name:port" or "[v6]:port" -> name, lowercased."""
    value = value.strip().lower()
    if value.startswith("["):
        return value[: value.find("]") + 1] if "]" in value else value
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


class HostGuard:
    """ASGI wrapper against DNS rebinding: the Host header, and the Origin header when a browser sends one, must
    name an allowed host (globs such as "*.ts.net" are fine). A page on evil.example that rebinds its name to
    127.0.0.1 still sends Host: evil.example, so it is turned away before it reaches auth or the tools."""

    def __init__(self, app: Any, hosts: list[str]):
        self.app = app
        self.hosts = [h.lower() for h in hosts]

    def allowed(self, host: str) -> bool:
        name = _host_name(host)
        return bool(name) and any(fnmatchcase(name, pattern) for pattern in self.hosts)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        host = headers.get(b"host", b"").decode("latin-1")
        if not self.allowed(host):
            log.warning("refused request for host %r", host[:100])
            await _respond(send, 421, b'{"error":"host not allowed"}')
            return
        origin = headers.get(b"origin", b"").decode("latin-1")
        if origin and not self.allowed(urlsplit(origin).netloc):
            log.warning("refused request from origin %r", origin[:100])
            await _respond(send, 403, b'{"error":"origin not allowed"}')
            return
        await self.app(scope, receive, send)


class RateLimit:
    """ASGI wrapper: at most `per_minute` authenticated HTTP requests a minute (token bucket), then 429.

    Every client shares the one bearer token, so this caps total spend on the cloud model if the token leaks.
    0 turns it off. /healthz is not counted.
    """

    def __init__(self, app: Any, per_minute: int, clock: Any = time.monotonic):
        self.app = app
        self.capacity = float(per_minute)
        self.tokens = float(per_minute)
        self.clock = clock
        self.last = clock()

    def take(self) -> bool:
        if self.capacity <= 0:
            return True
        now = self.clock()
        self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.capacity / 60)
        self.last = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("path") == "/healthz" or self.take():
            await self.app(scope, receive, send)
            return
        await _respond(send, 429, b'{"error":"rate limited"}', [(b"retry-after", b"10")])


class BearerAuth:
    """ASGI wrapper: every HTTP request needs `Authorization: Bearer <token>` (except GET /healthz)."""

    def __init__(self, app: Any, token: str):
        self.app = app
        self.token = token.encode()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("path") == "/healthz":
            await _respond(send, 200, b"ok")
            return
        header = dict(scope.get("headers") or []).get(b"authorization", b"")
        scheme, _, value = header.partition(b" ")
        if scheme.lower() != b"bearer" or not hmac.compare_digest(value.strip(), self.token):
            await _respond(send, 401, b'{"error":"unauthorized"}', [(b"www-authenticate", b"Bearer")])
            return
        await self.app(scope, receive, send)


async def _respond(send: Any, status: int, body: bytes, headers: list[tuple[bytes, bytes]] | None = None) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json" if body.startswith(b"{") else b"text/plain")]
            + (headers or []),
        }
    )
    await send({"type": "http.response.body", "body": body})


def ensure_token(cfg: dict[str, Any]) -> str:
    acfg = cfg["auth"]
    token = resolve_secret(acfg.get("token_env"), acfg.get("keychain_service"))
    if token:
        return token
    if sys.platform != "darwin":
        return file_token(Path(acfg.get("token_file") or "~/.config/mcp-proxy/token").expanduser())
    service = acfg.get("keychain_service") or "mcp-proxy-token"
    token = secrets.token_urlsafe(32)
    subprocess.run(
        ["security", "add-generic-password", "-U", "-s", service, "-a", "mcp-proxy", "-w", token],
        check=True,
        capture_output=True,
    )
    if keychain_secret(service) != token:
        raise RuntimeError("could not store proxy token in the keychain")
    log.warning(
        "generated a new bearer token and stored it in the keychain (service %r). "
        "Read it with: security find-generic-password -s %s -w",
        service,
        service,
    )
    return token


def file_token(path: Path, show: str = "mcp-proxy token") -> str:
    """Read the bearer token from `path`, creating it (mode 0600) on first use. For Linux, which has no keychain."""
    if path.exists():
        token = path.read_text().strip()
        if token:
            return token
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    os.chmod(path, 0o600)
    log.warning("generated a new bearer token in %s (print it with: %s)", path, show)
    return token
