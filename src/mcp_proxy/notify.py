"""Webhooks the relay sends when the Mac comes back online.

Two kinds of target:

- `relay.notify.webhooks` in the config: always pinged. The owner wrote them, so any URL works (a tailnet n8n too).
- one-time subscriptions an agent makes with `notify_when_online(url, note)`. Anyone with the relay token can make
  one, so the URL must be https, its host must match `relay.notify.allowed_hosts`, and every address it resolves to
  must be public. Otherwise a leaked relay token could make the Pi send requests into the home network or tailnet.

Every POST is signed: `X-Relay-Signature: t=<unix time>,v1=<hex HMAC-SHA256 of "<t>.<body>">`.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from .config import resolve_secret

log = logging.getLogger(__name__)

SIGNATURE_HEADER = "X-Relay-Signature"
MAX_URL_CHARS = 2000
MAX_NOTE_CHARS = 1000


class WebhookURLError(ValueError):
    """An agent-supplied webhook URL is not allowed."""


class ResolveError(WebhookURLError):
    """The URL's host did not resolve; may be temporary, so the delivery is retried."""


def sign(secret: str, body: bytes, ts: int | None = None) -> str:
    """The X-Relay-Signature header value for `body`."""
    ts = int(time.time()) if ts is None else ts
    mac = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


def verify(secret: str, body: bytes, header: str, tolerance: float = 300) -> bool:
    """Check an X-Relay-Signature header. Receivers can copy this; it rejects replays older than `tolerance` s."""
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        ts = int(parts["t"])
    except (ValueError, KeyError):
        return False
    if abs(time.time() - ts) > tolerance:
        return False
    return hmac.compare_digest(sign(secret, body, ts), header.strip())


def webhook_secret(ncfg: dict[str, Any]) -> str:
    """The signing secret: the env var named by secret_env, else secret_file (created, mode 0600, on first use)."""
    from .server import file_token

    return resolve_secret(ncfg.get("secret_env"), None) or file_token(
        Path(ncfg.get("secret_file") or "~/.config/mcp-proxy/webhook-secret").expanduser(),
        show="mcp-proxy token --webhook")


def iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else None


def check_agent_url(url: str, allowed_hosts: list[str]) -> str:
    """Validate a URL an agent gave `notify_when_online`. Returns it cleaned up, or raises WebhookURLError."""
    url = (url or "").strip()
    if not allowed_hosts:
        raise WebhookURLError("agent webhooks are off: the relay's owner has not set relay.notify.allowed_hosts")
    if len(url) > MAX_URL_CHARS:
        raise WebhookURLError(f"the URL is over {MAX_URL_CHARS} characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise WebhookURLError(f"not a valid URL: {exc}") from exc
    if parts.scheme != "https":
        raise WebhookURLError("the URL must start with https://")
    if parts.username or parts.password:
        raise WebhookURLError("the URL must not contain a user name or password")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise WebhookURLError("the URL has no host")
    if not any(fnmatch.fnmatchcase(host, pat.lower()) for pat in allowed_hosts):
        raise WebhookURLError(f"host {host!r} is not in relay.notify.allowed_hosts")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None  # a name, not an address: its addresses are checked when it is resolved, at send time
    if literal is not None and not literal.is_global:
        raise WebhookURLError(f"{host} is a private or reserved address")
    if port is not None and not 0 < port < 65536:
        raise WebhookURLError("bad port")
    return url


async def public_addresses_only(host: str, port: int) -> None:
    """Raise WebhookURLError unless every address `host` resolves to is public."""
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ResolveError(f"cannot resolve {host}: {exc}") from exc
    for info in infos:
        addr = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        if not addr.is_global:
            raise WebhookURLError(f"{host} resolves to {addr}, a private or reserved address")


@dataclass
class Subscription:
    id: str
    url: str
    note: str | None
    created: float
    expires: float
    status: str  # waiting | sent | failed | expired
    attempts: int = 0
    last_error: str | None = None
    finished: float | None = None


@dataclass
class Target:
    url: str
    secret: str
    agent: bool  # an agent's subscription: the URL gets the public-address check before every send
    subscription: Subscription | None = None


class SubscriptionStore:
    """One-time webhook subscriptions, in the relay's own SQLite database."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS subscriptions (
                id TEXT PRIMARY KEY, url TEXT NOT NULL, note TEXT, created REAL NOT NULL, expires REAL NOT NULL,
                status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, finished REAL
            );
            """
        )
        self.db.commit()

    def add(self, url: str, note: str | None, ttl: float) -> Subscription:
        now = time.time()
        sub = Subscription(id=secrets.token_urlsafe(12), url=url, note=note, created=now, expires=now + ttl,
                           status="waiting")
        self.db.execute(
            "INSERT INTO subscriptions (id, url, note, created, expires, status) VALUES (?, ?, ?, ?, ?, ?)",
            (sub.id, sub.url, sub.note, sub.created, sub.expires, sub.status),
        )
        self.db.commit()
        return sub

    def get(self, sub_id: str) -> Subscription | None:
        row = self.db.execute("SELECT * FROM subscriptions WHERE id = ?", (sub_id.strip(),)).fetchone()
        return Subscription(**dict(row)) if row else None

    def waiting(self) -> list[Subscription]:
        rows = self.db.execute("SELECT * FROM subscriptions WHERE status = 'waiting' ORDER BY created").fetchall()
        return [Subscription(**dict(r)) for r in rows]

    def update(self, sub_id: str, **fields: Any) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.db.execute(f"UPDATE subscriptions SET {cols} WHERE id = ?", (*fields.values(), sub_id))
        self.db.commit()

    def expire(self, keep_seconds: float) -> None:
        now = time.time()
        self.db.execute("UPDATE subscriptions SET status='expired', finished=? WHERE status='waiting' AND expires < ?",
                        (now, now))
        self.db.execute("DELETE FROM subscriptions WHERE finished IS NOT NULL AND finished < ?", (now - keep_seconds,))
        self.db.commit()


class Notifier:
    def __init__(
        self,
        cfg: dict[str, Any],
        db: sqlite3.Connection,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Callable[[str, int], Any] | None = None,
    ):
        ncfg = cfg.get("notify") or {}
        self.cfg = ncfg
        self.webhooks: list[dict[str, Any]] = [w if isinstance(w, dict) else {"url": w}
                                               for w in ncfg.get("webhooks") or []]
        self.allowed_hosts: list[str] = list(ncfg.get("allowed_hosts") or [])
        self.min_offline = float(ncfg.get("min_offline_seconds", 120))
        self.stable_checks = max(1, int(ncfg.get("stable_checks", 2)))
        self.timeout = float(ncfg.get("timeout", 10))
        self.attempts = max(1, int(ncfg.get("attempts", 3)))
        self.retry_delays = [float(d) for d in ncfg.get("retry_delays", [2, 10])]
        self.ttl = float(ncfg.get("subscription_ttl_hours", 24)) * 3600
        self.max_waiting = int(ncfg.get("max_subscriptions", 50))
        self.keep = float(cfg.get("keep_days", 2)) * 86400
        self.subs = SubscriptionStore(db)
        self._transport = transport
        self._resolve = resolve or public_addresses_only
        self._secret: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.webhooks or self.allowed_hosts)

    @property
    def agents_allowed(self) -> bool:
        return bool(self.allowed_hosts)

    def secret(self) -> str:
        if self._secret is None:
            self._secret = webhook_secret(self.cfg)
        return self._secret

    def subscribe(self, url: str, note: str | None) -> Subscription:
        url = check_agent_url(url, self.allowed_hosts)
        note = (note or "").strip()[:MAX_NOTE_CHARS] or None
        if len(self.subs.waiting()) >= self.max_waiting:
            raise WebhookURLError(f"{self.max_waiting} subscriptions are already waiting; try again later")
        return self.subs.add(url, note, self.ttl)

    def targets(self, include_config: bool = True) -> list[Target]:
        out = []
        for hook in self.webhooks if include_config else []:
            secret = resolve_secret(hook.get("secret_env"), None) or self.secret()
            out.append(Target(url=hook["url"], secret=secret, agent=False))
        for sub in self.subs.waiting():
            out.append(Target(url=sub.url, secret=self.secret(), agent=True, subscription=sub))
        return out

    async def mac_online(self, online_at: float, offline_since: float | None, queued_jobs: int,
                         include_config: bool = True) -> int:
        """Ping the config webhooks (unless include_config is False) and every waiting subscription.

        Returns how many were delivered.
        """
        self.subs.expire(self.keep)
        base = {
            "event": "mac_online",
            "online_at": iso(online_at),
            "offline_since": iso(offline_since),
            "offline_minutes": round((online_at - offline_since) / 60) if offline_since else None,
            "queued_jobs": queued_jobs,
        }
        targets = self.targets(include_config)
        if not targets:
            return 0
        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False,
                                     transport=self._transport) as client:
            results = await asyncio.gather(*(self._deliver(client, t, base) for t in targets))
        return sum(results)

    async def _deliver(self, client: httpx.AsyncClient, target: Target, base: dict[str, Any]) -> bool:
        sub = target.subscription
        payload = {**base, "delivery_id": secrets.token_urlsafe(12), "sent_at": iso(time.time())}
        if sub is not None:
            payload |= {"subscription_id": sub.id, "note": sub.note}
        body = json.dumps(payload).encode()
        error = "not sent"
        attempt = 0
        for attempt in range(1, self.attempts + 1):
            try:
                if target.agent:
                    parts = urlsplit(target.url)
                    await self._resolve(parts.hostname or "", parts.port or 443)
                resp = await client.post(target.url, content=body, headers={
                    "Content-Type": "application/json",
                    "User-Agent": "mcp-proxy-relay",
                    "X-Relay-Event": "mac_online",
                    SIGNATURE_HEADER: sign(target.secret, body),
                })
                if 200 <= resp.status_code < 300:
                    log.info("webhook delivered to %s (attempt %d)", _host(target.url), attempt)
                    if sub is not None:
                        self.subs.update(sub.id, status="sent", attempts=attempt, last_error=None,
                                         finished=time.time())
                    return True
                error = f"HTTP {resp.status_code}"
                retry = resp.status_code >= 500 or resp.status_code in (408, 429)
            except WebhookURLError as exc:
                error, retry = str(exc), isinstance(exc, ResolveError)
            except httpx.HTTPError as exc:
                error, retry = f"{type(exc).__name__}: {exc}"[:300], True
            log.warning("webhook to %s failed (attempt %d): %s", _host(target.url), attempt, error)
            if not retry or attempt == self.attempts:
                break
            await asyncio.sleep(self.retry_delays[min(attempt - 1, len(self.retry_delays) - 1)]
                                if self.retry_delays else 0)
        if sub is not None:
            self.subs.update(sub.id, status="failed", attempts=attempt, last_error=error, finished=time.time())
        return False


def _host(url: str) -> str:
    """For logs: the host only, since a webhook URL's path is often its secret."""
    return urlsplit(url).hostname or "?"
