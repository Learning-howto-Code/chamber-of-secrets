import asyncio
import json
import time

import httpx
import pytest

from mcp_proxy.config import DEFAULTS, _deep_merge
from mcp_proxy.notify import (SIGNATURE_HEADER, Notifier, WebhookURLError, check_agent_url, sign, verify)
from mcp_proxy.relay import JobStore, Relay

from test_relay import FakeLink

SECRET = "test-secret"


class Hooks:
    """Records webhook POSTs; `codes` is the queue of status codes to answer with (default 200)."""

    def __init__(self, codes=()):
        self.codes = list(codes)
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.codes.pop(0) if self.codes else 200)

    def bodies(self):
        return [json.loads(r.content) for r in self.requests]


async def public(host, port):
    return None


def make(monkeypatch, hooks: Hooks, notify=None, resolve=public, store=None) -> tuple[Relay, FakeLink]:
    monkeypatch.setenv("MCP_RELAY_WEBHOOK_SECRET", SECRET)
    ncfg = {"allowed_hosts": ["*.example.com"], "retry_delays": [0], **(notify or {})}
    cfg = _deep_merge(DEFAULTS, {"relay": {"notify": ncfg}})
    store = store or JobStore(":memory:")
    notifier = Notifier(cfg["relay"], store.db, transport=httpx.MockTransport(hooks.handler), resolve=resolve)
    link = FakeLink()
    return Relay(cfg, link=link, store=store, notifier=notifier), link


async def settle(relay: Relay):
    while relay._background:
        await asyncio.gather(*list(relay._background))


async def go_offline_then_back(relay: Relay, link: FakeLink, minutes_ago: float, checks: int = 2):
    link.up = False
    await relay.check()
    relay.offline_since = time.time() - minutes_ago * 60
    link.up = True
    for _ in range(checks):
        await relay.check()
    await settle(relay)


# ---- signing -------------------------------------------------------------------------------------------


def test_sign_and_verify():
    body = b'{"event":"mac_online"}'
    header = sign(SECRET, body)
    assert header.startswith("t=") and ",v1=" in header
    assert verify(SECRET, body, header)
    assert not verify("other", body, header)
    assert not verify(SECRET, body + b" ", header)
    assert not verify(SECRET, body, sign(SECRET, body, ts=int(time.time()) - 3600))  # replayed
    assert not verify(SECRET, body, "garbage")


# ---- agent URL checks ----------------------------------------------------------------------------------


@pytest.mark.parametrize("url, allowed, error", [
    ("https://hooks.example.com/x", [], "off"),
    ("http://hooks.example.com/x", ["*.example.com"], "https"),
    ("https://evil.com/x", ["*.example.com"], "allowed_hosts"),
    ("https://user:pw@hooks.example.com/x", ["*.example.com"], "user name"),
    ("https://10.0.0.5/x", ["*"], "private"),
    ("https://127.0.0.1/x", ["*"], "private"),
    ("https://100.101.102.103/x", ["*"], "private"),  # tailnet CGNAT range
    ("https://[::1]/x", ["*"], "private"),
    ("https://hooks.example.com:99999/x", ["*.example.com"], "valid"),
])
def test_bad_agent_urls(url, allowed, error):
    with pytest.raises(WebhookURLError, match=error):
        check_agent_url(url, allowed)


def test_good_agent_url():
    assert check_agent_url(" https://Hooks.Example.com/a?b=1 ", ["*.example.com"]) == "https://Hooks.Example.com/a?b=1"


# ---- the relay pings when the Mac is back ---------------------------------------------------------------


async def test_subscription_pinged_once_after_stable_return(monkeypatch):
    hooks = Hooks()
    relay, link = make(monkeypatch, hooks)
    await relay.check()  # offline
    out = await relay.notify_when_online("https://hooks.example.com/agent", "finish the Slack + iMessage digest")
    assert "Subscribed as" in out
    sub_id = out.split("`", 2)[1]

    link.up = True
    await relay.check()
    await settle(relay)
    assert hooks.requests == []  # one healthy check is not enough: could be a lid flap

    await relay.check()
    await settle(relay)
    [req] = hooks.requests
    assert str(req.url) == "https://hooks.example.com/agent"
    assert verify(SECRET, req.content, req.headers[SIGNATURE_HEADER])
    assert req.headers["X-Relay-Event"] == "mac_online"
    body = json.loads(req.content)
    assert body["event"] == "mac_online" and body["subscription_id"] == sub_id
    assert body["note"] == "finish the Slack + iMessage digest" and body["queued_jobs"] == 0
    assert relay.notifier.subs.get(sub_id).status == "sent"

    await relay.check()
    await settle(relay)
    assert len(hooks.requests) == 1  # one ping per subscription


async def test_config_webhook_only_after_long_outage(monkeypatch):
    hooks = Hooks()
    relay, link = make(monkeypatch, hooks, {"webhooks": [{"url": "http://n8n.tailnet.ts.net/hook"}]})
    await go_offline_then_back(relay, link, minutes_ago=0.5)
    assert hooks.requests == []  # 30 s is a flap, not an outage

    await go_offline_then_back(relay, link, minutes_ago=47)
    [body] = hooks.bodies()
    assert body["offline_minutes"] == 47 and "note" not in body
    assert verify(SECRET, hooks.requests[0].content, hooks.requests[0].headers[SIGNATURE_HEADER])


async def test_short_outage_still_pings_subscribers_but_not_config(monkeypatch):
    hooks = Hooks()
    relay, link = make(monkeypatch, hooks, {"webhooks": [{"url": "https://cfg.example.com/h"}]})
    await relay.check()
    await relay.notify_when_online("https://a.example.com/h", "x")
    await go_offline_then_back(relay, link, minutes_ago=0.5)
    assert [str(r.url) for r in hooks.requests] == ["https://a.example.com/h"]


async def test_queued_jobs_counted(monkeypatch):
    hooks = Hooks()
    relay, link = make(monkeypatch, hooks, {"webhooks": [{"url": "https://cfg.example.com/h"}]})
    await relay.forward("read my texts")
    await relay.forward("what's on tomorrow")
    await go_offline_then_back(relay, link, minutes_ago=10)
    assert hooks.bodies()[0]["queued_jobs"] == 2


async def test_per_webhook_secret(monkeypatch):
    monkeypatch.setenv("OWN_SECRET", "own")
    hooks = Hooks()
    relay, link = make(monkeypatch, hooks, {"webhooks": [{"url": "https://cfg.example.com/h",
                                                          "secret_env": "OWN_SECRET"}]})
    await go_offline_then_back(relay, link, minutes_ago=10)
    req = hooks.requests[0]
    assert verify("own", req.content, req.headers[SIGNATURE_HEADER])


async def test_retries_5xx_then_succeeds(monkeypatch):
    hooks = Hooks(codes=[503, 502, 200])
    relay, link = make(monkeypatch, hooks)
    await relay.check()
    sub_id = (await relay.notify_when_online("https://a.example.com/h")).split("`", 2)[1]
    await go_offline_then_back(relay, link, minutes_ago=10)
    assert len(hooks.requests) == 3
    sub = relay.notifier.subs.get(sub_id)
    assert sub.status == "sent" and sub.attempts == 3


async def test_4xx_not_retried(monkeypatch):
    hooks = Hooks(codes=[404])
    relay, link = make(monkeypatch, hooks)
    await relay.check()
    sub_id = (await relay.notify_when_online("https://a.example.com/h")).split("`", 2)[1]
    await go_offline_then_back(relay, link, minutes_ago=10)
    assert len(hooks.requests) == 1
    sub = relay.notifier.subs.get(sub_id)
    assert sub.status == "failed" and sub.last_error == "HTTP 404"


async def test_agent_url_resolving_to_private_address_is_not_sent(monkeypatch):
    async def private(host, port):
        raise WebhookURLError(f"{host} resolves to 192.168.1.10, a private or reserved address")

    hooks = Hooks()
    relay, link = make(monkeypatch, hooks, resolve=private)
    await relay.check()
    sub_id = (await relay.notify_when_online("https://rebind.example.com/h")).split("`", 2)[1]
    await go_offline_then_back(relay, link, minutes_ago=10)
    assert hooks.requests == []
    sub = relay.notifier.subs.get(sub_id)
    assert sub.status == "failed" and "private" in sub.last_error


async def test_dns_failure_is_retried(monkeypatch):
    from mcp_proxy.notify import ResolveError

    calls = []

    async def flaky(host, port):
        calls.append(host)
        if len(calls) == 1:
            raise ResolveError(f"cannot resolve {host}")

    hooks = Hooks()
    relay, link = make(monkeypatch, hooks, resolve=flaky)
    await relay.check()
    sub_id = (await relay.notify_when_online("https://a.example.com/h")).split("`", 2)[1]
    await go_offline_then_back(relay, link, minutes_ago=10)
    assert len(calls) == 2 and len(hooks.requests) == 1
    assert relay.notifier.subs.get(sub_id).status == "sent"


async def test_real_resolver_refuses_localhost():
    from mcp_proxy.notify import public_addresses_only

    with pytest.raises(WebhookURLError, match="private"):
        await public_addresses_only("localhost", 443)


# ---- tools ---------------------------------------------------------------------------------------------


async def test_notify_when_online_while_online_does_not_subscribe(monkeypatch):
    relay, link = make(monkeypatch, Hooks())
    link.up = True
    out = await relay.notify_when_online("https://a.example.com/h")
    assert "online now" in out and relay.notifier.subs.waiting() == []


async def test_notify_when_online_refuses_bad_url(monkeypatch):
    relay, _ = make(monkeypatch, Hooks())
    out = await relay.notify_when_online("https://192.168.1.1/h")
    assert out.startswith("Not subscribed") and relay.notifier.subs.waiting() == []


async def test_subscription_cap(monkeypatch):
    relay, _ = make(monkeypatch, Hooks(), {"max_subscriptions": 2})
    for _ in range(2):
        assert "Subscribed" in await relay.notify_when_online("https://a.example.com/h")
    assert "already waiting" in await relay.notify_when_online("https://a.example.com/h")


async def test_subscriptions_expire(monkeypatch):
    relay, _ = make(monkeypatch, Hooks())
    sub_id = (await relay.notify_when_online("https://a.example.com/h")).split("`", 2)[1]
    relay.notifier.subs.update(sub_id, expires=time.time() - 1)
    relay.notifier.subs.expire(relay.keep)
    assert relay.notifier.subs.get(sub_id).status == "expired"


async def test_mac_status(monkeypatch):
    relay, link = make(monkeypatch, Hooks())
    await relay.forward("x")
    await relay.notify_when_online("https://a.example.com/h")
    out = await relay.mac_status()
    assert "offline" in out and "Queued jobs: 1" in out and "subscriptions waiting: 1" in out
    link.up = True
    assert "just came back" in await relay.mac_status()
    await relay.mac_status()
    await settle(relay)
    assert (await relay.mac_status()).startswith("The Mac is online.")


async def test_offline_message_points_to_notify(monkeypatch):
    relay, _ = make(monkeypatch, Hooks())
    assert "notify_when_online" in await relay.forward("x")
    relay2, _ = make(monkeypatch, Hooks(), {"allowed_hosts": []})
    assert "notify_when_online" not in await relay2.forward("x")


async def test_tools_registered(monkeypatch):
    relay, _ = make(monkeypatch, Hooks())
    relay.register()
    names = {t.name for t in await relay.mcp.list_tools()}
    assert {"forward", "get_result", "mac_status", "notify_when_online"} <= names

    relay2, _ = make(monkeypatch, Hooks(), {"allowed_hosts": []})
    relay2.register()
    names2 = {t.name for t in await relay2.mcp.list_tools()}
    assert "mac_status" in names2 and "notify_when_online" not in names2


async def test_outage_survives_relay_restart(monkeypatch, tmp_path):
    hooks = Hooks()
    relay, link = make(monkeypatch, hooks, {"webhooks": [{"url": "https://cfg.example.com/h"}]},
                       store=JobStore(tmp_path / "r.db"))
    await relay.check()
    relay.offline_since = time.time() - 3600
    relay.store.set_meta("offline_since", str(relay.offline_since))

    relay2, link2 = make(monkeypatch, hooks, {"webhooks": [{"url": "https://cfg.example.com/h"}]},
                         store=JobStore(tmp_path / "r.db"))
    link2.up = True
    await relay2.check()
    await relay2.check()
    await settle(relay2)
    assert hooks.bodies()[0]["offline_minutes"] == 60
