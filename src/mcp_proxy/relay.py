"""Always-on relay (runs on a Raspberry Pi) in front of the Mac proxy.

Agents connect to the relay. When the Mac answers, requests pass straight through. When it doesn't, the
relay answers at once that the Mac is offline, queues the request, and runs it read-only when the Mac is
back; the agent collects the answer with `get_result`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import sqlite3
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx
from mcp import Client
from mcp.server.mcpserver import MCPServer

from .config import resolve_secret
from .notify import Notifier, WebhookURLError

UPSTREAM_TOKEN_HELP = ("set {env} to the Mac proxy's bearer token (in ~/.config/mcp-proxy/.env). The relay no longer "
                       "uses MCP_PROXY_TOKEN for the Mac: it has its own token for cloud agents, so a leaked relay "
                       "token cannot reach the Mac directly.")


class RelayTokenError(RuntimeError):
    """The relay's tokens are missing or the same."""


def upstream_token(cfg: dict[str, Any]) -> str | None:
    """The Mac proxy's token, which the relay sends upstream. Env var only (Linux has no keychain)."""
    return resolve_secret(cfg["relay"].get("upstream_token_env"), None)


def relay_tokens(cfg: dict[str, Any]) -> tuple[str, str]:
    """(inbound, upstream): the token cloud agents give the relay, and the Mac's token. Raises if unusable."""
    from .server import file_token

    rcfg = cfg["relay"]
    upstream = upstream_token(cfg)
    if not upstream:
        raise RelayTokenError(UPSTREAM_TOKEN_HELP.format(env=rcfg.get("upstream_token_env")))
    inbound = resolve_secret(rcfg.get("token_env"), None) or file_token(
        Path(rcfg.get("token_file") or "~/.config/mcp-proxy/relay-token").expanduser(), show="mcp-proxy token --relay")
    if secrets.compare_digest(inbound, upstream):
        raise RelayTokenError(
            f"the relay's own token ({rcfg.get('token_env')} or {rcfg.get('token_file')}) is the Mac's token. "
            "Give cloud agents a different one: unset the variable and the relay creates one "
            "(print it with: mcp-proxy token --relay).")
    return inbound, upstream

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
HEARTBEAT_MISSES = 2  # failed health checks in a row, mid-request, before the Mac counts as gone

RELAY_NOTE = """This endpoint is a relay in front of the user's Mac. If the Mac is asleep or offline, `forward` \
answers right away with a job id instead of waiting. The request is queued and runs automatically, read-only \
(lookups only: nothing is sent, deleted, played or changed), when the Mac is back online. Call `get_result` with \
the job id later to collect it. Requests that need an action must be sent again once the Mac is online. \
`mac_status` says whether the Mac is online right now."""

NOTIFY_NOTE = """For work that needs several `forward` calls in a row (reading a long iMessage thread, digging \
through Slack), don't rely on the queue: call `notify_when_online` with your webhook URL and a note saying what to \
pick up. The relay POSTs to that URL once the Mac is back and stable, and you can then run the calls live."""

DEFAULT_DESCRIPTION = "Run a task on the user's Mac using its local MCP tools. Describe what you want in plain language."


class MacUnreachable(Exception):
    """The Mac could not be reached; the request was never delivered."""


class MacDropped(Exception):
    """The connection broke after the request was sent; it may or may not have run."""


class MacAsleep(MacDropped):
    """The Mac stopped answering health checks while a request was running (lid closed, asleep, offline)."""


def _fmt(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M %Z") if ts else "never"


def delayed_request(job: "Job") -> str:
    """The request as replayed on the Mac: says when it was sent, so "today"/"tomorrow" keep their meaning."""
    return (f"[Sent {_fmt(job.created)} while the Mac was offline; read relative dates such as "
            f"'today' or 'tomorrow' from that time.]\n{job.request}")


# ---- job queue -----------------------------------------------------------------------------------------


@dataclass
class Job:
    id: str
    request: str
    server: str | None
    created: float
    status: str  # queued | running | done | failed | expired
    attempts: int = 0
    result: str | None = None
    note: str | None = None
    finished: float | None = None


class JobStore:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
            path = Path(path).expanduser()
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, request TEXT NOT NULL, server TEXT, created REAL NOT NULL,
                status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, result TEXT, note TEXT, finished REAL
            );
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            """
        )
        # A job left "running" by a crash or restart goes back in the queue.
        self.db.execute("UPDATE jobs SET status='queued' WHERE status='running'")
        self.db.commit()

    def add(self, request: str, server: str | None, note: str | None = None) -> Job:
        job = Job(id=secrets.token_urlsafe(16), request=request, server=server, created=time.time(),
                  status="queued", note=note)
        self.db.execute(
            "INSERT INTO jobs (id, request, server, created, status, note) VALUES (?, ?, ?, ?, ?, ?)",
            (job.id, job.request, job.server, job.created, job.status, job.note),
        )
        self.db.commit()
        return job

    def get(self, job_id: str) -> Job | None:
        row = self.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id.strip(),)).fetchone()
        return Job(**dict(row)) if row else None

    def pending(self) -> list[Job]:
        rows = self.db.execute("SELECT * FROM jobs WHERE status = 'queued' ORDER BY created").fetchall()
        return [Job(**dict(r)) for r in rows]

    def update(self, job_id: str, **fields: Any) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.db.execute(f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), job_id))
        self.db.commit()

    def expire(self, ttl_seconds: float, keep_seconds: float = 7 * 86400) -> int:
        now = time.time()
        cur = self.db.execute(
            "UPDATE jobs SET status='expired', finished=? WHERE status='queued' AND created < ?",
            (now, now - ttl_seconds),
        )
        self.db.execute("DELETE FROM jobs WHERE finished IS NOT NULL AND finished < ?", (now - keep_seconds,))
        self.db.commit()
        return cur.rowcount

    def meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))
        self.db.commit()


# ---- link to the Mac ----------------------------------------------------------------------------------


class MacLink:
    """Calls the Mac proxy's `forward` over MCP, telling "never delivered" apart from "dropped mid-way"."""

    def __init__(
        self,
        url: str,
        token: str | None,
        connect_timeout: float = 5.0,
        request_timeout: float = 300.0,
        target_factory: Callable[[], Any] | None = None,
        health: Callable[[], Any] | None = None,
    ):
        self.url = url
        self.token = token
        self.connect_timeout = connect_timeout
        self.request_timeout = request_timeout
        self._target_factory = target_factory or self._http_target
        self._health = health
        parts = urlsplit(url)
        self.health_url = f"{parts.scheme}://{parts.netloc}/healthz"

    def _http_target(self) -> Any:
        import httpx2
        from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

        headers = {"Authorization": f"Bearer {self.token}"} if self.token else None
        http = create_mcp_http_client(
            headers=headers, timeout=httpx2.Timeout(self.request_timeout, connect=self.connect_timeout)
        )
        return streamable_http_client(self.url, http_client=http), [http]

    async def healthy(self) -> bool:
        if self._health is not None:
            result = self._health()
            return bool(await result) if asyncio.iscoroutine(result) else bool(result)
        try:
            async with httpx.AsyncClient(timeout=self.connect_timeout) as client:
                resp = await client.get(self.health_url)
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    async def _session(self, stack: AsyncExitStack) -> Client:
        target = self._target_factory()
        if isinstance(target, tuple):
            target, extras = target
            for cm in extras:
                await stack.enter_async_context(cm)
        return await stack.enter_async_context(Client(target, read_timeout_seconds=self.request_timeout))

    async def forward(self, request: str, server: str | None = None, read_only: bool = False) -> str:
        args: dict[str, Any] = {"request": request}
        if server:
            args["server"] = server
        if read_only:
            args["read_only"] = True
        sent = False
        text = ""
        try:
            async with AsyncExitStack() as stack:
                client = await self._session(stack)
                sent = True
                result = await client.call_tool("forward", args)
                text = "\n".join(getattr(b, "text", "") for b in result.content or []) or "(no output)"
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 - transport errors arrive wrapped in exception groups
            if text:  # the answer arrived; only closing the session failed
                return text
            raise (MacDropped if sent else MacUnreachable)(_describe(exc)) from exc
        return text

    async def description(self) -> str | None:
        with contextlib.suppress(Exception):
            async with AsyncExitStack() as stack:
                client = await self._session(stack)
                for tool in (await client.list_tools()).tools:
                    if tool.name == "forward":
                        return tool.description
        return None


def _describe(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(_describe(e) for e in exc.exceptions)
    return f"{type(exc).__name__}: {exc}"[:300]


# ---- relay server -------------------------------------------------------------------------------------


class Relay:
    def __init__(self, cfg: dict[str, Any], link: MacLink | None = None, store: JobStore | None = None,
                 notifier: Notifier | None = None):
        rcfg = cfg["relay"]
        self.cfg = cfg
        self.ttl = float(rcfg.get("queue_ttl_hours", 24)) * 3600
        self.poll = float(rcfg.get("poll_seconds", 15))
        self.link = link or MacLink(
            rcfg["upstream_url"], upstream_token(cfg),
            connect_timeout=float(rcfg.get("connect_timeout", 5)),
            request_timeout=float(rcfg.get("request_timeout", 300)),
        )
        self.store = store or JobStore(rcfg.get("db", "~/.local/share/mcp-proxy/relay.db"))
        self.keep = float(rcfg.get("keep_days", 2)) * 86400
        self.online = False
        last = self.store.meta("last_seen")
        self.last_seen: float | None = float(last) if last else None
        # When the current outage began (the last time the Mac answered), kept across relay restarts. Cleared once
        # the Mac is back and stable, which is when webhooks fire.
        since = self.store.meta("offline_since")
        self.offline_since: float | None = float(since) if since else None
        self._up_streak = 0
        self.notifier = notifier or Notifier(rcfg, self.store.db)
        self._background: set[asyncio.Task] = set()
        self._drain_lock = asyncio.Lock()
        self.mcp = MCPServer(
            cfg["server"].get("name", "mcp-proxy"),
            instructions="Use `forward` to act on the user's Mac; if it is offline, collect queued answers with "
            "`get_result`.",
        )
        self._registered = False

    # ---- tools --------------------------------------------------------------------------------------

    async def forward(self, request: str, server: str | None = None) -> str:
        """Forward a task to the Mac, or queue it if the Mac is offline."""
        if self.online or await self.check():
            try:
                return await self._watched(self.link.forward(request, server))
            except MacUnreachable as exc:
                log.info("mac unreachable on forward: %s", exc)
                self._went_offline()
                return self._queued(request, server)
            except MacDropped as exc:
                log.warning("mac dropped mid-request: %s", exc)
                self._went_offline()
                return self._queued(
                    request, server,
                    lead="The Mac went offline while this request was running. Anything it started may or may "
                    "not have finished.",
                    note="dropped mid-request; rerun read-only",
                )
        return self._queued(request, server)

    async def get_result(self, job_id: str) -> str:
        """Get the answer to a request that was queued while the Mac was offline."""
        job = self.store.get(job_id)
        if job is None:
            return (f"No job {job_id[:40]!r}. Job ids are shown when a request is queued; results are kept for "
                    f"{self.keep / 86400:g} days.")
        when = _fmt(job.created)
        if job.status == "done":
            return f"Job {job.id} (queued {when}, ran {_fmt(job.finished)}, read-only):\n\n{job.result}"
        if job.status == "failed":
            return f"Job {job.id} failed after {job.attempts} attempts: {job.note or 'unknown error'}."
        if job.status == "expired":
            return f"Job {job.id} expired: the Mac did not come back within {self.ttl / 3600:.0f}h. Send it again."
        state = "running now" if job.status == "running" else "waiting for the Mac"
        return (f"Job {job.id} is {state} (queued {when}). Mac {self._status_line()}. Ask again later.")

    async def mac_status(self) -> str:
        """Whether the Mac is online right now, when it was last seen, and what is waiting for it."""
        await self.check()
        jobs = len(self.store.pending())
        subs = len(self.notifier.subs.waiting())
        if self.online and self.offline_since is None:
            head = "The Mac is online."
        elif self.online:
            head = (f"The Mac just came back (offline since {_fmt(self.offline_since)}); waiting for it to stay up "
                    f"before webhooks fire.")
        else:
            head = f"The Mac is offline (last seen {_fmt(self.last_seen)})."
        return f"{head} Queued jobs: {jobs}. Webhook subscriptions waiting: {subs}."

    async def notify_when_online(self, url: str, note: str | None = None) -> str:
        """Get a webhook POST when the Mac is back online, to then run several `forward` calls live."""
        if await self.check() and self.offline_since is None:
            return "The Mac is online now: go ahead with your `forward` calls. No subscription was made."
        try:
            sub = self.notifier.subscribe(url, note)
        except WebhookURLError as exc:
            return f"Not subscribed: {exc}."
        return (
            f"Subscribed as `{sub.id}`. When the Mac is back online and stable, the relay POSTs JSON "
            f"(event \"mac_online\", with your note and subscription_id) to that URL once, signed in the "
            f"X-Relay-Signature header. The subscription lapses after {self.notifier.ttl / 3600:g}h. "
            f"Mac {self._status_line()}."
        )

    # ---- state --------------------------------------------------------------------------------------

    def _status_line(self) -> str:
        return "online" if self.online else f"offline, last seen {_fmt(self.last_seen)}"

    def _went_offline(self) -> None:
        if self.online:
            log.info("mac is offline")
        self.online = False
        self._up_streak = 0
        if self.offline_since is None:
            self.offline_since = self.last_seen or time.time()
            self.store.set_meta("offline_since", str(self.offline_since))

    def _came_back(self) -> None:
        """Called on each healthy check. Once the Mac has stayed up long enough, fire the webhooks."""
        self._up_streak += 1
        if self.offline_since is None or self._up_streak < self.notifier.stable_checks:
            return
        since, now = self.offline_since, time.time()
        self.offline_since = None
        self.store.set_meta("offline_since", "")
        # A short outage pings only agents that asked to be told; config webhooks only hear about real outages.
        long_enough = now - since >= self.notifier.min_offline
        if not (long_enough and self.notifier.webhooks) and not self.notifier.subs.waiting():
            return
        log.info("mac back after %.0f min; sending webhooks", (now - since) / 60)
        task = asyncio.ensure_future(self._ping(now, since, long_enough))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _ping(self, now: float, since: float, include_config: bool) -> None:
        try:
            await self.notifier.mac_online(now, since, len(self.store.pending()), include_config=include_config)
        except Exception:  # noqa: BLE001 - a webhook problem must never take the relay down
            log.exception("webhook delivery failed")

    def _queued(self, request: str, server: str | None, lead: str = "", note: str | None = None) -> str:
        job = self.store.add(request, server, note=note)
        head = lead or f"The Mac is offline (last seen {_fmt(self.last_seen)})."
        return (
            f"{head} Your request was queued as job `{job.id}`. When the Mac is back it runs read-only: lookups "
            f"work, but nothing is sent, deleted, played or changed. Call `get_result` with job_id \"{job.id}\" "
            f"later. Queued jobs expire after {self.ttl / 3600:.0f}h."
        ) + (f"\n\n{NOTIFY_NOTE}" if self.notifier.agents_allowed else "")

    async def check(self) -> bool:
        up = await self.link.healthy()
        if up:
            self.last_seen = time.time()
            self.store.set_meta("last_seen", str(self.last_seen))
            if not self.online:
                log.info("mac is online")
                self.online = True
                await self.refresh_description()
            self._came_back()
        else:
            self._went_offline()
        return up

    async def _watched(self, call: Any) -> str:
        """Await a call to the Mac while checking its health every poll interval.

        If the Mac stops answering (lid closed, asleep, network gone), give up on the call at once and raise
        MacAsleep, instead of waiting out the full request timeout.
        """
        task = asyncio.ensure_future(call)
        misses = 0
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=self.poll)
                if done:
                    return task.result()
                if await self.link.healthy():
                    misses = 0
                    self.last_seen = time.time()
                    self.store.set_meta("last_seen", str(self.last_seen))
                else:
                    misses += 1
                    if misses >= HEARTBEAT_MISSES:
                        log.warning("mac stopped answering mid-request")
                        raise MacAsleep("the Mac stopped answering mid-request (asleep or offline)")
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task

    async def refresh_description(self) -> None:
        desc = await self.link.description()
        if desc and desc != self.store.meta("description"):
            self.store.set_meta("description", desc)
            self.register()

    async def drain(self) -> int:
        """Run queued jobs read-only, oldest first. Stops at the first sign the Mac is gone again."""
        ran = 0
        async with self._drain_lock:
            self.store.expire(self.ttl, self.keep)
            for job in self.store.pending():
                if not self.online:
                    break
                attempts = job.attempts + 1
                self.store.update(job.id, status="running", attempts=attempts)
                try:
                    text = await self._watched(self.link.forward(delayed_request(job), job.server, read_only=True))
                except MacAsleep as exc:
                    # The Mac went to sleep, not the job's fault: put it back without using up an attempt.
                    self.store.update(job.id, status="queued", attempts=job.attempts, note=str(exc))
                    self._went_offline()
                    break
                except (MacUnreachable, MacDropped) as exc:
                    status = "failed" if attempts >= MAX_ATTEMPTS else "queued"
                    self.store.update(job.id, status=status, note=str(exc),
                                      finished=time.time() if status == "failed" else None)
                    self._went_offline()
                    break
                self.store.update(job.id, status="done", result=text, note=None, finished=time.time())
                log.info("ran queued job %s", job.id)
                ran += 1
        return ran

    async def watch_forever(self) -> None:
        while True:
            try:
                if await self.check() and self.store.pending():
                    await self.drain()
                else:
                    self.store.expire(self.ttl, self.keep)
                self.notifier.subs.expire(self.keep)
            except Exception:  # noqa: BLE001 - the watcher must never die
                log.exception("relay watcher error")
            await asyncio.sleep(self.poll)

    # ---- serving ------------------------------------------------------------------------------------

    def register(self) -> None:
        if self._registered:
            for name in ("forward", "get_result", "mac_status", "notify_when_online"):
                with contextlib.suppress(Exception):
                    self.mcp.remove_tool(name)
        desc = self.store.meta("description") or DEFAULT_DESCRIPTION
        note = f"{RELAY_NOTE}\n\n{NOTIFY_NOTE}" if self.notifier.agents_allowed else RELAY_NOTE
        self.mcp.add_tool(self.forward, name="forward", description=f"{note}\n\n{desc}")
        self.mcp.add_tool(self.get_result, name="get_result",
                          description="Collect the answer to a request that `forward` queued while the Mac was "
                          "offline. Pass the job id it gave you.")
        self.mcp.add_tool(self.mac_status, name="mac_status",
                          description="Check whether the user's Mac is online right now, when it was last seen, "
                          "and how many queued jobs and webhook subscriptions are waiting for it. Cheap; call it "
                          "before starting several `forward` calls in a row, or when a webhook arrives.")
        if self.notifier.agents_allowed:
            self.mcp.add_tool(
                self.notify_when_online, name="notify_when_online",
                description="Ask to be pinged when the user's Mac is back online. `url`: your https webhook URL "
                "(its host must be one the relay's owner allowed). `note`: what you want to pick up, echoed back "
                "in the ping (up to 1000 characters). The relay POSTs JSON once the Mac is back and stable: "
                "{event: \"mac_online\", online_at, offline_since, offline_minutes, queued_jobs, subscription_id, "
                "note}, signed in the X-Relay-Signature header. One ping per subscription; it lapses after 24h. "
                "If the Mac is already online, nothing is subscribed: just go ahead.")
        self._registered = True

    async def serve_http(self, token: str) -> None:
        import uvicorn

        from .server import build_http_app

        scfg = self.cfg["relay"]
        await self.check()
        self.register()
        app = build_http_app(self.mcp, {**self.cfg, "server": {**self.cfg["server"], "host": scfg["host"]}}, token)
        config = uvicorn.Config(app, host=scfg["host"], port=int(scfg["port"]), log_level="info")
        watcher = asyncio.create_task(self.watch_forever())
        try:
            await uvicorn.Server(config).serve()
        finally:
            watcher.cancel()
