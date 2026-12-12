"""Long-lived MCP client connections to every discovered server."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import sys
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from mcp import Client, Implementation, StdioServerParameters
from mcp.client.stdio import stdio_client

from .discovery import ServerSpec, augmented_path

log = logging.getLogger(__name__)

# Each stdio server's stderr goes here: ~/Library/Logs on macOS, the XDG state folder on Linux.
LOG_DIR = (Path.home() / "Library" / "Logs" / "mcp-proxy" if sys.platform == "darwin"
           else Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "mcp-proxy" / "logs")
RECONNECT_BACKOFF = 30.0
CLIENT_INFO = Implementation(name="mcp-proxy", version="0.1.0")


@dataclass
class ToolInfo:
    server: str
    name: str
    description: str
    input_schema: dict[str, Any]
    qualified: str  # name the worker LLM sees, "<server>__<tool>"
    read_only_hint: bool | None = None  # from the server's ToolAnnotations, if any
    destructive_hint: bool | None = None

    @property
    def summary(self) -> str:
        first = (self.description or "").strip().splitlines()
        return first[0][:160] if first else ""


def qualify(server: str, tool: str) -> str:
    raw = f"{server}__{tool}"
    clean = re.sub(r"[^a-zA-Z0-9_-]", "_", raw)
    return clean[:64]


@dataclass
class ToolOutcome:
    text: str
    is_error: bool = False


def render_content(result: Any) -> ToolOutcome:
    """Flatten a CallToolResult into text the worker LLM can read."""
    parts: list[str] = []
    for block in getattr(result, "content", None) or []:
        kind = getattr(block, "type", "")
        if kind == "text":
            parts.append(block.text)
        elif kind in ("image", "audio"):
            size = len(getattr(block, "data", "") or "") * 3 // 4
            parts.append(f"[{kind}: {getattr(block, 'mime_type', '?')}, ~{size} bytes, omitted]")
        elif kind == "resource":
            res = block.resource
            text = getattr(res, "text", None)
            parts.append(text if text is not None else f"[resource {getattr(res, 'uri', '?')}, binary, omitted]")
        elif kind == "resource_link":
            parts.append(f"[resource link: {block.uri} {block.name}]")
        else:
            parts.append(str(block))
    structured = getattr(result, "structured_content", None)
    if structured and not parts:
        import json

        parts.append(json.dumps(structured, default=str))
    return ToolOutcome(text="\n".join(parts) or "(no output)", is_error=bool(getattr(result, "is_error", False)))


@dataclass
class Upstream:
    spec: ServerSpec
    target_factory: Callable[[ServerSpec], Any]
    connect_timeout: float = 45.0
    status: str = "idle"  # idle | connecting | up | down
    error: str | None = None
    tools: list[ToolInfo] = field(default_factory=list)
    client: Client | None = None
    _task: asyncio.Task[None] | None = None
    _ready: asyncio.Event = field(default_factory=asyncio.Event)
    _stop: asyncio.Event = field(default_factory=asyncio.Event)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _connect_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _last_attempt: float = 0.0

    @property
    def name(self) -> str:
        return self.spec.name

    async def _supervise(self) -> None:
        """Own the client context for its whole life, so it opens and closes in one task."""
        try:
            async with AsyncExitStack() as stack:
                target = self.target_factory(self.spec)
                if isinstance(target, tuple):  # (transport, extra async context managers)
                    target, extras = target
                    for cm in extras:
                        await stack.enter_async_context(cm)
                client = await stack.enter_async_context(
                    Client(target, client_info=CLIENT_INFO, read_timeout_seconds=300)
                )
                self.tools = await self._list_tools(client)
                self.client = client
                self.status, self.error = "up", None
                self._ready.set()
                log.info("connected %s (%d tools)", self.name, len(self.tools))
                await self._stop.wait()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 - one broken server must not take down the rest
            self.error = _describe_exc(exc)
            log.warning("server %s failed: %s", self.name, self.error)
        finally:
            self.client = None
            if self.status != "idle":
                self.status = "down"
            self._ready.set()

    async def _list_tools(self, client: Client) -> list[ToolInfo]:
        tools: list[ToolInfo] = []
        cursor: str | None = None
        for _ in range(50):
            page = await client.list_tools(cursor=cursor)
            for t in page.tools:
                ann = getattr(t, "annotations", None)
                tools.append(
                    ToolInfo(
                        server=self.name,
                        name=t.name,
                        description=t.description or "",
                        input_schema=t.input_schema or {"type": "object", "properties": {}},
                        qualified=qualify(self.name, t.name),
                        read_only_hint=getattr(ann, "read_only_hint", None),
                        destructive_hint=getattr(ann, "destructive_hint", None),
                    )
                )
            cursor = page.next_cursor
            if not cursor:
                break
        return tools

    async def connect(self, force: bool = False) -> bool:
        async with self._connect_lock:
            if self.status == "up":
                return True
            if not force and time.monotonic() - self._last_attempt < RECONNECT_BACKOFF and self.status == "down":
                return False
            self._last_attempt = time.monotonic()
            await self._shutdown_task()
            self._ready = asyncio.Event()
            self._stop = asyncio.Event()
            self.status = "connecting"
            self._task = asyncio.create_task(self._supervise(), name=f"upstream:{self.name}")
            try:
                await asyncio.wait_for(self._ready.wait(), timeout=self.connect_timeout)
            except asyncio.TimeoutError:
                self.error = f"timed out after {self.connect_timeout:.0f}s connecting"
                log.warning("server %s: %s", self.name, self.error)
                await self._shutdown_task()
                self.status = "down"
            return self.status == "up"

    async def call(self, tool: str, arguments: dict[str, Any], timeout: float) -> ToolOutcome:
        if self.status != "up" and not await self.connect():
            return ToolOutcome(f"server {self.name} is unavailable: {self.error}", is_error=True)
        assert self.client is not None
        async with self._lock:
            try:
                result = await asyncio.wait_for(self.client.call_tool(tool, arguments), timeout=timeout)
            except asyncio.TimeoutError:
                return ToolOutcome(f"tool {tool} timed out after {timeout:.0f}s", is_error=True)
            except Exception as exc:  # noqa: BLE001
                msg = _describe_exc(exc)
                if self._task is None or self._task.done():
                    self.status = "down"
                return ToolOutcome(f"tool {tool} failed: {msg}", is_error=True)
        return render_content(result)

    async def ping(self, timeout: float = 10.0) -> bool:
        """Cheap liveness check for an "up" server; a dead one is marked down so connect() rebuilds it."""
        if self.status != "up" or self.client is None:
            return False
        try:
            async with self._lock:
                await asyncio.wait_for(self.client.list_tools(), timeout=timeout)
            return True
        except Exception as exc:  # noqa: BLE001
            self.error = f"stale connection: {_describe_exc(exc)}"
            log.info("server %s: %s", self.name, self.error)
            self.status = "down"
            await self._shutdown_task()
            self.status = "down"
            return False

    async def _shutdown_task(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        self._stop.set()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=10)
        except (asyncio.TimeoutError, Exception):
            task.cancel()
            with contextlib.suppress(BaseException):
                await task

    async def close(self) -> None:
        self.status = "idle"
        await self._shutdown_task()


def _describe_exc(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(_describe_exc(e) for e in exc.exceptions)
    return f"{type(exc).__name__}: {exc}"


def default_target(spec: ServerSpec, extra_path: list[str] | None = None) -> Any:
    """Build the transport the mcp Client should use for a spec."""
    if spec.transport == "stdio":
        env = {"PATH": augmented_path(extra_path), **spec.env}
        if "PATH" in spec.env:
            # Keep the server's own PATH first but still let it find common tools.
            env["PATH"] = spec.env["PATH"] + ":" + augmented_path(extra_path)
        params = StdioServerParameters(command=spec.command or "", args=spec.args, env=env, cwd=spec.cwd)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        errlog = open(LOG_DIR / f"{spec.name}.stderr.log", "a", buffering=1)  # noqa: SIM115
        return stdio_client(params, errlog=errlog), [_closing(errlog)]

    import httpx2
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    if spec.transport == "sse":
        from mcp.client.sse import sse_client

        return sse_client(spec.url or "", headers=spec.headers or None)
    http = create_mcp_http_client(headers=spec.headers or None)
    assert isinstance(http, httpx2.AsyncClient)
    return streamable_http_client(spec.url or "", http_client=http), [http]


@contextlib.asynccontextmanager
async def _closing(fh: Any):
    try:
        yield fh
    finally:
        fh.close()


class UpstreamPool:
    def __init__(
        self,
        specs: list[ServerSpec],
        connect_timeout: float = 45.0,
        target_factory: Callable[[ServerSpec], Any] | None = None,
        extra_path: list[str] | None = None,
    ):
        factory = target_factory or (lambda s: default_target(s, extra_path))
        self.upstreams: dict[str, Upstream] = {
            s.name: Upstream(spec=s, target_factory=factory, connect_timeout=connect_timeout) for s in specs
        }

    async def __aenter__(self) -> "UpstreamPool":
        await self.connect_all()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def connect_all(self) -> None:
        await asyncio.gather(*(u.connect(force=True) for u in self.upstreams.values()))

    async def close(self) -> None:
        await asyncio.gather(*(u.close() for u in self.upstreams.values()), return_exceptions=True)

    def tools(self, servers: list[str] | None = None) -> list[ToolInfo]:
        names = servers if servers is not None else list(self.upstreams)
        out: list[ToolInfo] = []
        for name in names:
            up = self.upstreams.get(name)
            if up:
                out.extend(up.tools)
        return out

    async def call(self, server: str, tool: str, arguments: dict[str, Any], timeout: float) -> ToolOutcome:
        up = self.upstreams.get(server)
        if up is None:
            return ToolOutcome(f"unknown server {server}", is_error=True)
        return await up.call(tool, arguments, timeout)
