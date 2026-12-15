"""OpenAI-compatible chat clients for the worker LLMs (local Ollama, Hack Club AI or OpenRouter)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx

from .config import resolve_secret

log = logging.getLogger(__name__)

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)


class BackendError(Exception):
    def __init__(self, message: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class UnsafeBackendError(ValueError):
    """A backend marked private would send data off this Mac."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = ""


@dataclass
class ChatReply:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    message: dict[str, Any] = field(default_factory=dict)  # assistant message to append to history
    truncated: bool = False  # the reply hit the output-token cap, so its end is missing


def strip_think(text: str | None) -> str:
    return _THINK.sub("", text or "").strip()


class ChatBackend:
    def __init__(
        self,
        name: str,
        base_url: str,
        model: str,
        api_key: str | None = None,
        private: bool = False,
        timeout: float = 120,
        transport: httpx.AsyncBaseTransport | None = None,
        max_tokens: int | None = None,
        reasoning: bool | None = None,
    ):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.private = private
        self.timeout = timeout
        self._transport = transport
        # Hack Club AI and OpenRouter check a request against the spending limit using its worst-case cost, which
        # without max_tokens is the model's full output length; a cap keeps pricier models from failing with 402.
        self.max_tokens = int(max_tokens) if max_tokens else None
        # None leaves it to the model. False turns thinking off: thinking counts toward max_tokens, so on a long
        # structured answer it can use up the cap and leave the reply cut off or empty.
        self.reasoning = reasoning
        if private:
            assert_local(base_url, model)

    def _client(self) -> httpx.AsyncClient:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return httpx.AsyncClient(timeout=self.timeout, headers=headers, transport=self._transport)

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        json_mode: bool = False,
        temperature: float = 0.2,
    ) -> ChatReply:
        body: dict[str, Any] = {"model": model or self.model, "messages": messages, "temperature": temperature}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if self.max_tokens:
            body["max_tokens"] = self.max_tokens
        if self.reasoning is False and self.private:
            # Ollama ignores `reasoning` and `think` on /v1; only reasoning_effort "none" stops a thinking model
            # (qwen3.5 wrote ~2000 hidden tokens, about two minutes, before even a one-line answer).
            body["reasoning_effort"] = "none"
        elif self.reasoning is not None:
            body["reasoning"] = {"enabled": self.reasoning}
        async with self._client() as client:
            resp = await client.post(f"{self.base_url}/chat/completions", json=body)
        if resp.status_code >= 400:
            retry_after = None
            if resp.headers.get("retry-after"):
                try:
                    retry_after = float(resp.headers["retry-after"])
                except ValueError:
                    pass
            raise BackendError(
                f"{self.name} returned HTTP {resp.status_code}: {resp.text[:300]}",
                status=resp.status_code,
                retry_after=retry_after,
            )
        data = resp.json()
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        calls: list[ToolCall] = []
        for i, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            raw = fn.get("arguments") or "{}"
            if isinstance(raw, dict):
                args, raw = raw, json.dumps(raw)
            else:
                try:
                    args = json.loads(raw) if raw.strip() else {}
                except json.JSONDecodeError:
                    args = {"__unparsed__": raw}
            calls.append(ToolCall(id=tc.get("id") or f"call_{i}", name=fn.get("name", ""), arguments=args, raw_arguments=raw))
        assistant = {"role": "assistant", "content": msg.get("content") or ""}
        if msg.get("tool_calls"):
            assistant["tool_calls"] = [
                {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.raw_arguments or "{}"}}
                for c in calls
            ]
        return ChatReply(content=strip_think(msg.get("content")), tool_calls=calls, message=assistant,
                         truncated=choice.get("finish_reason") == "length")

    async def chat_with_retry(self, *args: Any, **kwargs: Any) -> ChatReply:
        """One retry on 429/5xx when the wait is short."""
        try:
            try:
                return await self.chat(*args, **kwargs)
            except BackendError as exc:
                if exc.status != 429 and (exc.status or 0) < 500:
                    raise
                wait = min(exc.retry_after or 2.0, 10.0)
                log.info("%s: HTTP %s, retrying in %.0fs", self.name, exc.status, wait)
                await asyncio.sleep(wait)
                return await self.chat(*args, **kwargs)
        except httpx.TimeoutException as exc:  # str(exc) is usually empty
            raise BackendError(f"{self.name} timed out after {self.timeout:.0f}s") from exc
        except httpx.HTTPError as exc:
            raise BackendError(f"{self.name} request failed: {exc or type(exc).__name__}") from exc


def assert_local(base_url: str, model: str) -> None:
    host = (urlparse(base_url).hostname or "").lower()
    if host not in LOCAL_HOSTS:
        raise UnsafeBackendError(f"private backend must run on localhost, got {base_url}")
    if "cloud" in model.lower():
        raise UnsafeBackendError(f"model {model!r} is an Ollama cloud model; it would send data off this Mac")


# Cloud providers, in the order `backends.provider: auto` tries them. Both speak the OpenRouter API with the same
# model slugs (Hack Club AI proxies OpenRouter), so only the URL and key differ.
REMOTE_PROVIDERS = ("hackclub", "openrouter")
PROVIDER_LABELS = {"hackclub": "Hack Club AI", "openrouter": "OpenRouter"}
_PROVIDER_ALIASES = {None: "auto", "": "auto", "auto": "auto", "remote": "auto"}


@dataclass
class RemoteProvider:
    name: str  # "hackclub" or "openrouter"
    settings: dict[str, Any]  # its block under `backends`
    api_key: str | None

    @property
    def label(self) -> str:
        return PROVIDER_LABELS.get(self.name, self.name)


def provider_label(name: str) -> str:
    """'Hack Club AI' for 'hackclub' or 'hackclub-screen'; the name itself for anything else."""
    return PROVIDER_LABELS.get(name.split("-", 1)[0], name)


def remote_provider(cfg: dict[str, Any], choice: str | None = None, worker: bool = False) -> RemoteProvider | None:
    """The cloud provider to use and its key.

    `choice` is "hackclub", "openrouter", or "auto"/"remote"/None to follow `backends.provider`. With auto, the
    first provider in REMOTE_PROVIDERS that has a key wins. `worker=True` skips providers with `enabled: false`
    (that flag only keeps public work on Ollama; the screen and librarian still use the key). When no candidate has
    a key, the first candidate comes back with api_key None, so callers can say which key is missing. None only
    when there is no candidate at all (worker=True and every provider disabled).
    """
    bcfg = cfg["backends"]
    choice = _PROVIDER_ALIASES.get(choice, choice)
    if choice == "auto":
        choice = _PROVIDER_ALIASES.get(bcfg.get("provider"), bcfg.get("provider"))
    if choice != "auto" and choice not in REMOTE_PROVIDERS:
        raise ValueError(f"unknown provider {choice!r}; use auto, {', '.join(REMOTE_PROVIDERS)}")
    names = REMOTE_PROVIDERS if choice == "auto" else (choice,)
    candidates = [(n, bcfg.get(n) or {}) for n in names]
    if worker:
        candidates = [(n, s) for n, s in candidates if s.get("enabled", True)]
    if not candidates:
        return None
    for name, settings in candidates:
        key = resolve_secret(settings.get("api_key_env"), settings.get("keychain_service"))
        if key:
            return RemoteProvider(name, settings, key)
    name, settings = candidates[0]
    return RemoteProvider(name, settings, None)


def missing_key_hint(cfg: dict[str, Any], choice: str | None = None) -> str:
    """'HCAI_KEY or OPENROUTER_API_KEY' for auto, one name for a fixed provider."""
    bcfg = cfg["backends"]
    choice = _PROVIDER_ALIASES.get(choice, choice)
    if choice == "auto":
        choice = _PROVIDER_ALIASES.get(bcfg.get("provider"), bcfg.get("provider"))
    names = REMOTE_PROVIDERS if choice == "auto" else (choice,)
    return " or ".join(f"{PROVIDER_LABELS.get(n, n)} ({(bcfg.get(n) or {}).get('api_key_env')})" for n in names)


def build_backends(cfg: dict[str, Any]) -> tuple[ChatBackend, ChatBackend | None]:
    bcfg = cfg["backends"]
    o = bcfg["ollama"]
    local = ChatBackend("ollama", o["base_url"], o["model"], private=True, timeout=o.get("timeout", 180),
                        reasoning=o.get("reasoning", False))
    if o.get("router_model"):
        assert_local(o["base_url"], o["router_model"])
    remote: ChatBackend | None = None
    p = remote_provider(cfg, worker=True)
    if p and p.api_key:
        h = p.settings
        remote = ChatBackend(p.name, h["base_url"], h["model"], api_key=p.api_key, timeout=h.get("timeout", 120),
                             max_tokens=h.get("max_tokens"))
        log.info("public work runs on %s (%s)", p.label, h["model"])
    elif p:
        log.warning("no API key for %s; public work will run on Ollama", missing_key_hint(cfg))
    return local, remote
