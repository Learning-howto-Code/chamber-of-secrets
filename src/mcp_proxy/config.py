"""Proxy configuration: defaults merged with ~/.config/mcp-proxy/config.yaml."""

from __future__ import annotations

import copy
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path(os.environ.get("MCP_PROXY_CONFIG", "~/.config/mcp-proxy/config.yaml")).expanduser()

# Tools that send things, delete things, spend money or move hardware are off until allowed.
# Patterns are case-insensitive globs matched against "<server>__<tool>".
DEFAULT_DENY = [
    "*__*send*",
    "*__*delete*",
    "*__*trash*",
    "*__*remove*",
    "*__*cancel*",
    "*__*create_event*",
    "*__*update_event*",
    "*__*_setup",
    "bambu-printer__start_print*",
    "bambu-printer__print_*",
    "bambu-printer__pause_print",
    "bambu-printer__resume_print",
    "bambu-printer__upload_*",
    "bambu-printer__set_*",
    "bambu-printer__skip_objects",
    "bambu-printer__clear_hms_errors",
    "bambu-printer__reread_ams_rfid",
    "bambu-printer__x2d_native_control",
    "bambu-printer__*_call",
    "bambu-printer__cad_run",
    "bambu-printer__bambu_connect_import_file",
    "bambu-printer__*_edit_model",
]

# Servers that always run on local Ollama and whose output is always redacted. Config cannot change this.
ALWAYS_LOCAL = ["mac-messages"]

DEFAULTS: dict[str, Any] = {
    "server": {
        "host": "127.0.0.1",
        "port": 8765,
        "path": "/mcp",
        "name": "mcp-proxy",
        # Host names (globs) the HTTP server answers to, on top of localhost. Anything else gets 421, which stops
        # DNS rebinding from a web page. Tailscale serve and Funnel send the machine's *.ts.net name.
        "allowed_hosts": ["*.ts.net"],
        "max_body_bytes": 1024 * 1024,
        # Authenticated HTTP requests per minute, shared by every client (one tool call is a few requests).
        # Caps what a leaked token can spend. 0 turns it off.
        "rate_limit_per_minute": 120,
    },
    # Token this server accepts. Lookup: env var, then the macOS keychain; on Linux (the Pi) a 0600 file instead.
    "auth": {"token_env": "MCP_PROXY_TOKEN", "keychain_service": "mcp-proxy-token",
             "token_file": "~/.config/mcp-proxy/token"},
    "discovery": {
        "sources": ["claude_code", "claude_code_settings", "claude_desktop", "desktop_extensions"],
        "exclude": [],
        "extra_servers": {},
        "extra_path": [],
    },
    "routing": {
        # Globs on server name. Anything not listed falls to `default`.
        "private": ["mac-messages", "apple-calendar", "imessage*", "*mail*", "*contacts*"],
        "public": ["spotify*", "music-vibes", "bambu-printer"],
        "default": "private",
    },
    # deny_destructive: tools whose server marks them destructive (MCP destructiveHint) are off unless allowed.
    "tools": {"deny": DEFAULT_DENY, "allow": [], "deny_destructive": True},
    "backends": {
        # Cloud provider for public work, the injection screen and the librarian: "auto" (Hack Club AI if its key
        # is set, else OpenRouter), "hackclub" or "openrouter".
        "provider": "auto",
        "ollama": {
            "base_url": "http://localhost:11434/v1",
            "model": "qwen3.5:4b",
            "router_model": None,  # defaults to `model`
            "timeout": 180,
            # False: no thinking before the answer. On a small local model thinking took minutes a step, so agents'
            # MCP calls timed out. None leaves it to the model.
            "reasoning": False,
        },
        "hackclub": {
            "enabled": True,
            "base_url": "https://ai.hackclub.com/proxy/v1",
            "model": "deepseek/deepseek-v4-pro",
            "api_key_env": "HCAI_KEY",
            "keychain_service": "mcp-proxy-hackclub",
            "timeout": 120,
            # Output cap per request. Hack Club prices a request at its worst case before running it, so without
            # a cap some models are refused with HTTP 402 (spending limit). Leaves room for reasoning models.
            "max_tokens": 8192,
        },
        "openrouter": {
            "enabled": True,  # false keeps public work off it; the screen and librarian may still use the key
            "base_url": "https://openrouter.ai/api/v1",
            "model": "deepseek/deepseek-v4-pro",
            "api_key_env": "OPENROUTER_API_KEY",
            "keychain_service": "mcp-proxy-openrouter",
            "timeout": 120,
            "max_tokens": 8192,  # same reason as Hack Club: OpenRouter also checks credit against the worst case
        },
    },
    # Every `forward` request is screened for prompt injection on the cloud provider before anything else runs.
    # Uses that provider's base_url and key (`provider` here overrides `backends.provider`). Fails closed: no key,
    # an error or an unclear verdict blocks the request.
    "screening": {"model": "openai/gpt-oss-safeguard-20b", "timeout": 30, "max_tokens": 2048},
    # Servers whose tool output has contact details redacted (ALWAYS_LOCAL servers are always included).
    "redact": {"servers": ["mac-messages"]},
    # Settings for `mcp-proxy relay`, the always-on relay that runs on another machine (a Raspberry Pi).
    "relay": {
        "upstream_url": None,  # the Mac proxy's tailnet URL, e.g. https://<mac-name>.<tailnet>.ts.net/mcp
        # Two different tokens: the one cloud agents give the relay, and the Mac's own token, which only the relay
        # holds. A leaked relay token then cannot reach the Mac directly or the memory library.
        "token_env": "MCP_RELAY_TOKEN",  # token the relay accepts; else read from (or created in) token_file
        "token_file": "~/.config/mcp-proxy/relay-token",
        "upstream_token_env": "MCP_PROXY_UPSTREAM_TOKEN",  # the Mac proxy's token, sent upstream
        "host": "127.0.0.1",
        "port": 8766,
        "db": "~/.local/share/mcp-proxy/relay.db",
        "queue_ttl_hours": 24,
        "poll_seconds": 15,
        "connect_timeout": 5,
        "request_timeout": 300,
        "keep_days": 2,  # finished jobs (requests and answers) are deleted after this many days
        # Webhooks POSTed when the Mac comes back online, so agents can run several forward calls live.
        "notify": {
            "webhooks": [],  # always pinged: [{"url": ..., "secret_env": optional own signing secret}]
            "allowed_hosts": [],  # host globs agents may give notify_when_online; empty = that tool is off
            "secret_env": "MCP_RELAY_WEBHOOK_SECRET",  # signing secret; else read from (or created in) secret_file
            "secret_file": "~/.config/mcp-proxy/webhook-secret",
            "min_offline_seconds": 120,  # config webhooks fire only after an outage at least this long
            "stable_checks": 2,  # healthy checks in a row before the Mac counts as back
            "timeout": 10,
            "attempts": 3,  # tries per webhook; retried on timeouts, 408, 429 and 5xx
            "retry_delays": [2, 10],
            "subscription_ttl_hours": 24,
            "max_subscriptions": 50,
        },
    },
    "worker": {
        "max_steps": 8,
        "tool_timeout": 60,
        "request_timeout": 240,  # a forward call always answers within this many seconds
        "connect_timeout": 45,
        "max_output_chars_per_call": 4000,
        "max_output_chars_total": 20000,
        "max_request_chars": 8000,  # longer forward requests are refused before screening
    },
    # Shared memory library: memory_post / memory_recall / memory_read tools, filed by a librarian model.
    "memory": {
        "enabled": True,
        "path": "~/memory-library",
        "inbox_scan_seconds": 60,
        "wait_seconds": 40,
        "max_post_chars": 32000,  # longer posts are refused before screening
        "min_free_mb": 200,  # log a warning when the library's disk has less free space than this
        "max_query_chars": 1000,  # longest memory_post(wait=true) holds a call open; MCP clients often give up at 60 s
        "librarian": {
            # "remote" follows backends.provider, so it runs on the Pi; "hackclub" or "openrouter" pins one;
            # "ollama" runs it on this machine.
            "backend": "remote",
            "model": None,  # defaults to the backend's model
            # Cloud providers only. Filing is extraction, and thinking used up max_tokens before the answer on long
            # posts. None leaves it to the model, for models that refuse the setting.
            "reasoning": False,
            "max_attempts": 3,
            "max_note_chars": 16000,
            "context_chars": 8000,
        },
        "recall": {"max_files": 6, "max_chars": 12000},
        # Every memory_post and memory_recall is screened for prompt injection first (fails closed).
        # remote/hackclub/openrouter use the same model as `screening` with that provider's key; ollama runs it on
        # this machine (needs a local safeguard model, e.g. `ollama pull gpt-oss-safeguard:20b`).
        "screening": {"backend": "remote", "model": None, "timeout": 60},
        "git": {
            "remote": "origin",
            "branch": "main",
            "author_name": "Librarian",
            "author_email": "librarian@mcp-proxy.local",
        },
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILES = [PROJECT_ROOT / ".env", Path("~/.config/mcp-proxy/.env").expanduser()]


def load_env_files(paths: list[Path] | None = None) -> list[str]:
    """Load KEY=VALUE lines into os.environ without overriding variables already set.

    Returns the names that were loaded (never the values).
    """
    loaded: list[str] = []
    for path in paths if paths is not None else ENV_FILES:
        try:
            lines = path.read_text().splitlines()
        except (FileNotFoundError, PermissionError, IsADirectoryError):
            continue
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.removeprefix("export ").partition("=")
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            elif " #" in value:
                value = value.split(" #", 1)[0].rstrip()
            if key and key not in os.environ:
                os.environ[key] = value
                loaded.append(key)
    if loaded:
        log.info("loaded %d variable(s) from .env", len(loaded))
    return loaded


def load_config(path: Path | None = None) -> dict[str, Any]:
    load_env_files()
    path = path or DEFAULT_CONFIG_PATH
    user: dict[str, Any] = {}
    if path.exists():
        user = yaml.safe_load(path.read_text()) or {}
        log.info("loaded config from %s", path)
    else:
        log.info("no config at %s, using defaults", path)
    return _deep_merge(DEFAULTS, user)


def keychain_secret(service: str | None) -> str | None:
    """Read a generic password from the macOS login keychain."""
    if not service:
        return None
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def resolve_secret(env_name: str | None, keychain_service: str | None) -> str | None:
    if env_name and os.environ.get(env_name):
        return os.environ[env_name]
    return keychain_secret(keychain_service)
