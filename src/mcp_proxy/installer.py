"""Guided install for macOS and Linux (`mcp-proxy install`), and `mcp-proxy connect` for agent settings.

`install.sh` at the repo root makes the venv and then runs `mcp-proxy install`, so this module can use the
package's dependencies. It asks which pieces to run on this machine, collects keys and tokens, writes the
config, installs the background services (launchd on macOS, systemd user units on Linux), offers to expose them
with Tailscale, and ends by printing what an agent needs to connect.
"""

from __future__ import annotations

import asyncio
import getpass
import json
import os
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx
import yaml

from .config import DEFAULT_CONFIG_PATH, PROJECT_ROOT, _deep_merge, load_config, load_env_files, resolve_secret

HACKCLUB_DASHBOARD = "https://ai.hackclub.com/dashboard"


class InstallError(Exception):
    """A step that cannot go on; the message says what to do."""


# --------------------------------------------------------------------------------------------------- modes


@dataclass(frozen=True)
class Mode:
    name: str
    summary: str
    server: str | None  # "proxy": forward (+ memory if `memory`); "memory": memory tools only; None: no server
    relay: bool
    memory: bool

    @property
    def pieces(self) -> list[str]:
        out = []
        if self.server:
            out.append("server")
        if self.relay:
            out.append("relay")
        if self.memory:
            out.append("sync")
        return out


MODES: dict[str, Mode] = {
    "both": Mode("both", "proxy and memory library together (a Mac that runs everything)", "proxy", False, True),
    "proxy": Mode("proxy", "just the proxy, for this machine's MCP servers (the library runs elsewhere)",
                  "proxy", False, False),
    "library": Mode("library", "just the shared memory library", "memory", False, True),
    "relay": Mode("relay", "just the relay that queues requests while the Mac is offline", None, True, False),
    "library+relay": Mode("library+relay", "memory library and relay (a Raspberry Pi in front of the Mac)",
                          "memory", True, True),
}
MODE_NAMES = list(MODES)
PIECES = ["server", "relay", "sync"]

LAUNCHD_LABELS = {"server": "com.mcp-proxy", "relay": "com.mcp-proxy.relay", "sync": "com.mcp-proxy.memory-sync"}
SYSTEMD_NAMES = {"server": "mcp-proxy", "relay": "mcp-proxy-relay", "sync": "mcp-proxy-memory-sync"}
LOG_NAMES = {"server": "proxy.log", "relay": "relay.log", "sync": "memory-sync.log"}
# System units from the old Pi script (deploy/pi/install.sh). They hold port 8765, so they must go.
LEGACY_SYSTEM_UNITS = ["mcp-memory.service", "mcp-memory-sync.timer", "mcp-memory-sync.service"]
MAC_PATH = "{home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def piece_label(piece: str, mode: Mode) -> str:
    if piece == "server":
        return "proxy server" if mode.server == "proxy" else "memory library server"
    return {"relay": "relay", "sync": "nightly library backup"}[piece]


def piece_args(piece: str, mode: Mode) -> list[str]:
    if piece == "server":
        return ["serve", "--http"] + (["--memory-only"] if mode.server == "memory" else [])
    if piece == "relay":
        return ["relay"]
    return ["memory", "sync"]


def launchd_plist(piece: str, mode: Mode, project: Path, home: Path, sync_time: tuple[int, int] = (3, 15)) -> bytes:
    log = str(home / "Library/Logs/mcp-proxy" / LOG_NAMES[piece])
    plist: dict[str, Any] = {
        "Label": LAUNCHD_LABELS[piece],
        "ProgramArguments": [str(project / "venv/bin/python"), "-m", "mcp_proxy", *piece_args(piece, mode)],
        "WorkingDirectory": str(project),
        "EnvironmentVariables": {"PATH": MAC_PATH.format(home=home)},
        "StandardOutPath": log,
        "StandardErrorPath": log,
        "Umask": 0o077,  # tokens, logs and the library are owner-only
    }
    if piece == "sync":
        # If the Mac is asleep at that time, launchd runs the job when it wakes.
        plist["StartCalendarInterval"] = {"Hour": sync_time[0], "Minute": sync_time[1]}
    else:
        plist.update(RunAtLoad=True, KeepAlive=True, ThrottleInterval=15)
    return plistlib.dumps(plist)


def _sd_escape(value: str) -> str:
    value = value.replace("%", "%%")
    return f'"{value}"' if re.search(r'[\s"\\]', value) else value


# Works in every systemd user instance.
HARDENING = """\
NoNewPrivileges=yes
UMask=0077
RestrictSUIDSGID=yes
LockPersonality=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
"""
# Read-only OS and private /tmp. User units can only do this with unprivileged user namespaces, so the installer
# tests for it first (SystemdServices.sandbox_supported).
SANDBOX = """\
ProtectSystem=strict
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
"""


def systemd_units(piece: str, mode: Mode, project: Path, sync_time: tuple[int, int] = (3, 15),
                  sandbox: bool = False, writable: list[str] | tuple[str, ...] = ()) -> dict[str, str]:
    """Unit files (name -> text) for a systemd user instance. `writable`: paths outside home the sandbox allows."""
    name = SYSTEMD_NAMES[piece]
    argv = [str(project / "venv/bin/python"), "-m", "mcp_proxy", *piece_args(piece, mode)]
    service = (
        "# Written by `mcp-proxy install`; rerun it instead of editing this file.\n"
        "[Unit]\n"
        f"Description=mcp-proxy {piece_label(piece, mode)}\n\n"
        "[Service]\n"
        f"WorkingDirectory={str(project).replace('%', '%%')}\n"
        "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin\n"
        f"ExecStart={' '.join(_sd_escape(a) for a in argv)}\n"
        + HARDENING
    )
    if sandbox:
        service += SANDBOX + "ReadWritePaths=" + " ".join(["%h", *(_sd_escape(w) for w in writable)]) + "\n"
    if piece == "sync":
        units = {f"{name}.service": service + "Type=oneshot\n"}
        units[f"{name}.timer"] = (
            "# Written by `mcp-proxy install`. Persistent=true runs a missed backup after the machine was off.\n"
            "[Unit]\n"
            "Description=Nightly memory library backup\n\n"
            "[Timer]\n"
            f"OnCalendar=*-*-* {sync_time[0]:02d}:{sync_time[1]:02d}:00\n"
            "Persistent=true\n"
            "RandomizedDelaySec=5min\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n"
        )
        return units
    return {f"{name}.service": service + "Restart=always\nRestartSec=5\n\n[Install]\nWantedBy=default.target\n"}


# --------------------------------------------------------------------------------------------------- files


def read_env_var(path: Path, name: str) -> str | None:
    try:
        lines = path.read_text().splitlines()
    except (FileNotFoundError, PermissionError, IsADirectoryError):
        return None
    for line in lines:
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and key.strip() == name:
            return value.strip().strip("\"'")
    return None


def write_env_var(path: Path, name: str, value: str) -> None:
    """Set NAME=value in a .env file (mode 0600), replacing an existing line and keeping the others."""
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        lines = []
    out, done = [], False
    for line in lines:
        key, sep, _ = line.strip().removeprefix("export ").partition("=")
        if sep and key.strip() == name:
            if not done:
                out.append(f"{name}={value}")
                done = True
            continue
        out.append(line)
    if not done:
        out.append(f"{name}={value}")
    write_private(path, "\n".join(out) + "\n")


def delete_env_var(path: Path, name: str) -> bool:
    """Remove NAME from a .env file. Returns whether it was there."""
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return False
    keep = [line for line in lines if line.strip().removeprefix("export ").partition("=")[0].strip() != name]
    if len(keep) == len(lines):
        return False
    write_private(path, "\n".join(keep) + ("\n" if keep else ""))
    return True


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(path, 0o600)


CONFIG_HEADER = """\
# mcp-proxy config, written by `mcp-proxy install` (rerun it to change modes).
# Every other setting has a default; see config.example.yaml in the project for all of them.
"""


def write_config(path: Path, updates: dict[str, Any]) -> str:
    """Merge `updates` into the config file. An existing file is backed up first. Returns what happened."""
    if path.exists():
        current = yaml.safe_load(path.read_text()) or {}
        merged = _deep_merge(current, updates)
        if merged == current:
            return f"{path} already up to date"
        backup = path.with_name(f"{path.name}.bak-{datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(path, backup)
        path.write_text(CONFIG_HEADER + yaml.safe_dump(merged, sort_keys=False))
        return f"updated {path} (the old file, with its comments, is at {backup})"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(CONFIG_HEADER + yaml.safe_dump(updates, sort_keys=False))
    return f"created {path}"


def config_updates(mode: Mode, library_path: str | None = None, upstream_url: str | None = None) -> dict[str, Any]:
    updates: dict[str, Any] = {}
    if mode.server == "proxy":
        updates["server"] = {"name": "mcp-proxy"}
        updates["auth"] = {"token_env": "MCP_PROXY_TOKEN", "keychain_service": "mcp-proxy-token"}
    elif mode.server == "memory":
        # The library's own token, never the Mac's: the memory server refuses to start with the Mac's token.
        updates["server"] = {"name": "memory-library"}
        updates["auth"] = {"token_env": "MCP_MEMORY_TOKEN", "keychain_service": "mcp-memory-token"}
    if mode.server:
        updates["memory"] = {"enabled": mode.memory}
    if mode.memory and library_path:
        updates.setdefault("memory", {})["path"] = library_path
    if mode.relay and upstream_url:
        updates["relay"] = {"upstream_url": upstream_url}
    return updates


def normalize_url(url: str) -> str:
    url = url.strip()
    if "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    if parts.path in ("", "/"):
        url = url.rstrip("/") + "/mcp"
    return url


def parse_time(text: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", text)
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        return None
    return int(m[1]), int(m[2])


# --------------------------------------------------------------------------------------------------- endpoints


def endpoints_for(mode: Mode, cfg: dict[str, Any], host: str | None, exposure: str = "public") -> list[dict[str, str]]:
    """Where agents connect. `host` is this machine's Tailscale name; None means local URLs only.

    exposure: "public" (Funnel) or "tailnet" (tailscale serve, used for a proxy that sits behind a relay).
    """
    path = cfg["server"]["path"]
    sport, rport = int(cfg["server"]["port"]), int(cfg["relay"]["port"])

    def url(port: int, public_port: int | None = None) -> str:
        if not host:
            return f"http://127.0.0.1:{port}{path}"
        return f"https://{host}{f':{public_port}' if public_port else ''}{path}"

    scope = exposure if host else "local"
    # "auth" names the token an endpoint takes: "server" (this machine's proxy or library) or "relay".
    if mode.name in ("both", "proxy"):
        return [{"name": "mcp-proxy", "url": url(sport), "scope": scope, "auth": "server"}]
    if mode.name == "library":
        return [{"name": "memory-library", "url": url(sport), "scope": scope, "auth": "server"}]
    if mode.name == "relay":
        return [{"name": "mcp-proxy", "url": url(rport), "scope": scope, "auth": "relay"}]
    return [
        {"name": "mcp-proxy", "url": url(rport), "scope": scope, "auth": "relay"},
        {"name": "memory-library", "url": url(sport, 8443), "scope": scope, "auth": "server"},
    ]


def tailscale_commands(mode: Mode, cfg: dict[str, Any], exposure: str = "public") -> list[list[str]]:
    sport, rport = str(cfg["server"]["port"]), str(cfg["relay"]["port"])
    if mode.name in ("both", "proxy"):
        if exposure == "tailnet":
            return [["funnel", "--https=443", "off"], ["serve", "--bg", sport]]
        return [["funnel", "--bg", sport]]
    if mode.name == "library":
        return [["funnel", "--bg", sport]]
    if mode.name == "relay":
        return [["funnel", "--bg", rport]]
    return [["funnel", "--bg", rport], ["funnel", "--bg", "--https=8443", sport]]


def connect_text(endpoints: list[dict[str, str]], tokens: dict[str, str | None], command: str = "mcp-proxy") -> str:
    """What agents need: each URL with its own token, a Claude Code command and a JSON config."""
    width = max(len(e["name"]) for e in endpoints) + 2
    lines = ["Connect your agents", "-------------------"]

    def tok(e: dict[str, str]) -> str | None:
        return tokens.get(e.get("auth", "server"))

    for e in endpoints:
        note = {
            "local": "  (this machine only; expose it with Tailscale to reach it from elsewhere)",
            "tailnet": "  (tailnet only: the relay's upstream_url; its token is the relay's MCP_PROXY_UPSTREAM_TOKEN)",
        }.get(e.get("scope", ""), "")
        lines.append(f"  {e['name']:<{width}}{e['url']}{note}")
        lines.append(f"  {'':<{width}}token: {tok(e) or '(not set yet)'}")
    agent_facing = [e for e in endpoints if e.get("scope") != "tailnet"]
    if agent_facing:
        lines += ["", "Every request needs the header:  Authorization: Bearer <token>", "", "Claude Code:"]
        for e in agent_facing:
            lines.append(f'  claude mcp add --transport http {e["name"]} {e["url"]} '
                         f'--header "Authorization: Bearer {tok(e) or "<token>"}"')
        servers = {e["name"]: {"type": "http", "url": e["url"],
                               "headers": {"Authorization": f"Bearer {tok(e) or '<token>'}"}} for e in agent_facing}
        lines += ["", "Other MCP clients (JSON config):", json.dumps({"mcpServers": servers}, indent=2)]
    lines += ["", f"Show this again any time with: {command} connect"]
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------------- prompts


class UI:
    """Terminal prompts. With assume_yes every question takes its default and secrets come back empty."""

    def __init__(
        self,
        assume_yes: bool = False,
        inp: Callable[[str], str] | None = None,
        secret: Callable[[str], str] | None = None,
        out: Callable[[str], None] | None = None,
        color: bool | None = None,
    ):
        self.assume_yes = assume_yes
        self._input = inp or input
        self._secret = secret or getpass.getpass
        self._out = out or print
        self.color = sys.stdout.isatty() if color is None else color
        self._step = 0

    def _c(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def title(self, text: str) -> None:
        self._out("")
        self._out(self._c("1", text))
        self._out(self._c("1", "=" * len(text)))

    def step(self, text: str) -> None:
        self._step += 1
        self._out("")
        self._out(self._c("1;36", f"[{self._step}] {text}"))

    def say(self, text: str = "") -> None:
        self._out(f"    {text}" if text else "")

    def ok(self, text: str) -> None:
        self._out(f"    {self._c('32', 'ok')}  {text}")

    def warn(self, text: str) -> None:
        self._out(f"    {self._c('33', '!!')}  {text}")

    def ask(self, prompt: str, default: str | None = None, required: bool = False) -> str:
        if self.assume_yes:
            if required and not default:
                raise InstallError(f"no answer for {prompt!r} with --yes")
            return default or ""
        suffix = f" [{default}]" if default else ""
        while True:
            answer = self._input(f"    {prompt}{suffix}: ").strip()
            if answer:
                return answer
            if default or not required:
                return default or ""
            self.warn("This one is needed.")

    def yes(self, prompt: str, default: bool = True) -> bool:
        if self.assume_yes:
            return default
        hint = "Y/n" if default else "y/N"
        while True:
            answer = self._input(f"    {prompt} [{hint}]: ").strip().lower()
            if not answer:
                return default
            if answer in ("y", "yes"):
                return True
            if answer in ("n", "no"):
                return False

    def choose(self, prompt: str, options: list[tuple[str, str]], default: str) -> str:
        if self.assume_yes:
            return default
        self.say(prompt)
        for i, (key, label) in enumerate(options, 1):
            mark = self._c("1", " (default)") if key == default else ""
            self.say(f"  {i}) {key:<14} {label}{mark}")
        keys = [k for k, _ in options]
        while True:
            answer = self._input(f"    Choose 1-{len(options)} [{keys.index(default) + 1}]: ").strip()
            if not answer:
                return default
            if answer.isdigit() and 1 <= int(answer) <= len(options):
                return keys[int(answer) - 1]
            if answer in keys:
                return answer

    def secret(self, prompt: str) -> str:
        if self.assume_yes:
            return ""
        return self._secret(f"    {prompt}").strip()


def _run(cmd: list[str], capture: bool = True, timeout: float | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=capture, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


# --------------------------------------------------------------------------------------------------- services


class LaunchdServices:
    def __init__(self, home: Path, project: Path, run: Callable[..., subprocess.CompletedProcess]):
        self.home, self.project, self.run = home, project, run
        self.dir = home / "Library/LaunchAgents"
        self.domain = f"gui/{os.getuid()}"

    def available(self) -> tuple[bool, str]:
        return True, ""

    def path(self, piece: str) -> Path:
        return self.dir / f"{LAUNCHD_LABELS[piece]}.plist"

    def install(self, piece: str, mode: Mode, sync_time: tuple[int, int]) -> None:
        (self.home / "Library/Logs/mcp-proxy").mkdir(parents=True, exist_ok=True)
        self.dir.mkdir(parents=True, exist_ok=True)
        target = self.path(piece)
        target.write_bytes(launchd_plist(piece, mode, self.project, self.home, sync_time))
        self.run(["launchctl", "bootout", self.domain, str(target)])
        for attempt in range(3):  # bootout finishes in the background; bootstrap can fail right after it
            r = self.run(["launchctl", "bootstrap", self.domain, str(target)])
            if r.returncode == 0:
                return
            time.sleep(1 + attempt)
        raise InstallError(f"launchctl could not load {target}: {(r.stderr or r.stdout).strip()}")

    def remove(self, piece: str) -> bool:
        target = self.path(piece)
        if not target.exists():
            return False
        self.run(["launchctl", "bootout", self.domain, str(target)])
        target.unlink()
        return True

    def log_hint(self, piece: str) -> str:
        return f"tail -f ~/Library/Logs/mcp-proxy/{LOG_NAMES[piece]}"


class SystemdServices:
    def __init__(self, home: Path, project: Path, run: Callable[..., subprocess.CompletedProcess]):
        self.home, self.project, self.run = home, project, run
        self.dir = home / ".config/systemd/user"
        self._available: tuple[bool, str] | None = None
        self.sandbox = False
        self.writable: list[str] = []

    def sandbox_supported(self) -> bool:
        """Whether this user instance can run a unit with a read-only OS and private /tmp (needs user namespaces)."""
        r = self.run(["systemd-run", "--user", "--wait", "--quiet", "--collect", "-p", "ProtectSystem=strict",
                      "-p", "PrivateTmp=yes", "-p", "PrivateDevices=yes", "/bin/true"], timeout=60)
        return r.returncode == 0

    def available(self) -> tuple[bool, str]:
        if self._available is None:
            r = self.run(["systemctl", "--user", "show-environment"])
            self._available = (r.returncode == 0, (r.stderr or r.stdout or "").strip())
        return self._available

    def install(self, piece: str, mode: Mode, sync_time: tuple[int, int]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        for name, text in systemd_units(piece, mode, self.project, sync_time, self.sandbox, self.writable).items():
            (self.dir / name).write_text(text)
        if not self.available()[0]:
            return
        name = SYSTEMD_NAMES[piece]
        self.run(["systemctl", "--user", "daemon-reload"])
        unit = f"{name}.timer" if piece == "sync" else f"{name}.service"
        r = self.run(["systemctl", "--user", "enable", "--now", unit])
        if r.returncode != 0:
            raise InstallError(f"systemctl could not start {unit}: {(r.stderr or r.stdout).strip()}")
        if piece != "sync":
            self.run(["systemctl", "--user", "restart", unit])  # pick up new code and config on a rerun

    def remove(self, piece: str) -> bool:
        name = SYSTEMD_NAMES[piece]
        files = [self.dir / f"{name}.timer", self.dir / f"{name}.service"]
        present = [f for f in files if f.exists()]
        if not present:
            return False
        if self.available()[0]:
            self.run(["systemctl", "--user", "disable", "--now", *[f.name for f in present]])
        for f in present:
            f.unlink()
        if self.available()[0]:
            self.run(["systemctl", "--user", "daemon-reload"])
        return True

    def log_hint(self, piece: str) -> str:
        return f"journalctl --user -u {SYSTEMD_NAMES[piece]} -f"


# --------------------------------------------------------------------------------------------------- installer


async def check_hackclub_key(cfg: dict[str, Any], key: str) -> tuple[bool | None, str]:
    """True: the key works. False: Hack Club rejected it. None: could not tell (network, rate limit, ...)."""
    from .llm import BackendError, ChatBackend

    h = cfg["backends"]["hackclub"]
    backend = ChatBackend("hackclub-check", h["base_url"], cfg["screening"]["model"], api_key=key, timeout=30,
                          max_tokens=16)
    try:
        await backend.chat([{"role": "user", "content": "Reply with OK."}], temperature=0)
    except BackendError as exc:
        if exc.status in (401, 403):
            return False, "Hack Club rejected the key"
        return None, str(exc)
    except (httpx.HTTPError, ValueError) as exc:
        return None, str(exc)
    return True, "the key works"


class Installer:
    def __init__(
        self,
        ui: UI,
        *,
        system: str | None = None,
        home: Path | None = None,
        project: Path = PROJECT_ROOT,
        config_path: Path | None = None,
        run: Callable[..., subprocess.CompletedProcess] = _run,
        which: Callable[[str], str | None] = shutil.which,
        legacy_dir: Path = Path("/etc/systemd/system"),
    ):
        self.ui = ui
        self.system = system or ("mac" if sys.platform == "darwin" else "linux")
        self.home = home or Path.home()
        self.project = project
        self.config_path = config_path or DEFAULT_CONFIG_PATH
        self.conf_dir = self.config_path.parent
        self.env_path = self.conf_dir / ".env"
        self.state_path = self.conf_dir / "install.json"
        self.run = run
        self.which = which
        self.legacy_dir = legacy_dir
        cls = LaunchdServices if self.system == "mac" else SystemdServices
        self.services = cls(self.home, project, run)

    # ---- helpers

    @property
    def env_files(self) -> list[Path]:
        return [self.project / ".env", self.env_path]

    def tilde(self, path: Path | str) -> str:
        s, h = str(path), str(self.home)
        return "~" + s[len(h):] if s == h or s.startswith(h + "/") else s

    def load_state(self) -> dict[str, Any]:
        try:
            return json.loads(self.state_path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def load_cfg(self) -> dict[str, Any]:
        load_env_files(self.env_files)
        return load_config(self.config_path)

    def store_secret(self, name: str, value: str, keychain_service: str | None = None) -> str:
        """Save a secret where the proxy reads it. Returns where it went (for display)."""
        os.environ[name] = value
        for path in self.env_files:  # one that already holds it wins, or the old value would shadow the new one
            if read_env_var(path, name) is not None:
                write_env_var(path, name, value)
                return self.tilde(path)
        if self.system == "mac" and keychain_service:
            self.run(["security", "add-generic-password", "-U", "-s", keychain_service, "-a", "mcp-proxy",
                      "-w", value])
            check = self.run(["security", "find-generic-password", "-s", keychain_service, "-w"])
            if check.returncode == 0 and check.stdout.strip() == value:
                return f"the keychain (item {keychain_service})"
            self.ui.warn("Could not save it in the keychain; using the .env file instead.")
        write_env_var(self.env_path, name, value)
        return self.tilde(self.env_path)

    def persist_from_shell(self, name: str, value: str, keychain_service: str | None = None) -> None:
        """Save a secret that only the installer's shell has: the background services never see that shell."""
        if os.environ.get(name) != value or any(read_env_var(f, name) is not None for f in self.env_files):
            return
        self.ui.ok(f"saved it in {self.store_secret(name, value, keychain_service)} so the services can read it")

    # ---- steps

    def pick_mode(self, name: str | None, state: dict[str, Any]) -> Mode:
        if name:
            return MODES[name]
        default = state.get("mode") or ("both" if self.system == "mac" else "library+relay")
        self.ui.step("What should this machine run?")
        return MODES[self.ui.choose("Pick a mode:", [(m.name, m.summary) for m in MODES.values()], default)]

    def setup_hackclub_key(self, cfg: dict[str, Any], mode: Mode) -> None:
        h = cfg["backends"]["hackclub"]
        env_name = h.get("api_key_env") or "HCAI_KEY"
        self.ui.step("Hack Club AI key")
        uses = "screening every request for prompt injection"
        if mode.memory:
            uses += " and the librarian that files memory posts"
        self.ui.say(f"Used for {uses}. Without it, requests are refused.")
        existing = resolve_secret(env_name, h.get("keychain_service") if self.system == "mac" else None)
        if existing and self.ui.yes(f"Found a key (ending {existing[-4:]}). Keep it?", True):
            self.ui.ok("keeping the current key")
            self.persist_from_shell(env_name, existing, h.get("keychain_service"))
            return
        if self.ui.assume_yes:
            self.ui.warn(f"No key. Set {env_name} and rerun, or add it to {self.tilde(self.env_path)}.")
            return
        self.ui.say(f"Get one at {HACKCLUB_DASHBOARD}")
        while True:
            key = self.ui.secret("Paste the key (hidden; Enter to skip): ")
            if not key:
                self.ui.warn(f"Skipped. Add it later as {env_name}=... in {self.tilde(self.env_path)}.")
                return
            ok, msg = asyncio.run(check_hackclub_key(cfg, key))
            if ok is False:
                self.ui.warn(f"{msg}.")
                if self.ui.yes("Try another key?", True):
                    continue
                return
            if ok is None:
                self.ui.warn(f"Could not check the key right now ({msg[:120]}); saving it anyway.")
            where = self.store_secret(env_name, key, h.get("keychain_service"))
            self.ui.ok(f"{'checked and ' if ok else ''}saved in {where}")
            return

    def ask_upstream(self, cfg: dict[str, Any]) -> str:
        self.ui.step("Where is the Mac's proxy?")
        self.ui.say("The relay passes requests to the proxy on your Mac over the tailnet. On the Mac, install")
        self.ui.say("mode `both` or `proxy` and pick 'tailnet only'; it prints the URL to use here.")
        current = cfg["relay"].get("upstream_url")
        suggestions = self.tailscale_mac_peers()
        for s in suggestions[:3]:
            self.ui.say(f"  seen on your tailnet: {s}")
        default = current or os.environ.get("RELAY_UPSTREAM_URL") or (suggestions[0] if suggestions else None)
        url = normalize_url(self.ui.ask("Mac proxy URL (https://<mac-name>.<tailnet>.ts.net/mcp)", default,
                                        required=True))
        status = self.probe_health(url)
        if status == 200:
            self.ui.ok(f"the Mac answers at {url}")
        elif status:
            self.ui.warn(f"{urlsplit(url).netloc} answered HTTP {status}; check the URL.")
        else:
            self.ui.warn("Could not reach the Mac now. That's fine if it's asleep; the relay checks every 15 s.")
        return url

    def probe_health(self, url: str) -> int | None:
        """HTTP status of GET /healthz on the server behind `url`, or None if it can't be reached."""
        parts = urlsplit(url)
        try:
            return httpx.get(f"{parts.scheme}://{parts.netloc}/healthz", timeout=5).status_code
        except httpx.HTTPError:
            return None

    def ask_library_path(self, cfg: dict[str, Any]) -> str:
        self.ui.step("Memory library")
        self.ui.say("A folder of Markdown files the librarian keeps up to date.")
        return self.ui.ask("Library folder", str(cfg["memory"].get("path") or "~/memory-library"))

    def setup_tokens(self, mode: Mode, cfg: dict[str, Any]) -> dict[str, str | None]:
        """Set up every token this mode needs. Returns the ones agents use, by kind ("server", "relay")."""
        self.ui.step("Bearer tokens")
        self.ui.say("Each server has its own token, so a leaked one only opens its own door.")
        tokens: dict[str, str | None] = {}
        if mode.relay:
            self.setup_upstream_token(cfg)
        if mode.server:
            tokens["server"] = self.setup_server_token(mode, cfg)
        if mode.relay:
            tokens["relay"] = self.setup_relay_token(cfg)
        return tokens

    def setup_upstream_token(self, cfg: dict[str, Any]) -> None:
        """The Mac proxy's token, which only the relay holds."""
        env = cfg["relay"].get("upstream_token_env") or "MCP_PROXY_UPSTREAM_TOKEN"
        self.ui.say("The relay talks to the Mac with the Mac's token (agents never get that one). On the Mac, run:")
        self.ui.say("  ~/mcp_proxy/venv/bin/mcp-proxy token")
        existing = os.environ.get(env)
        legacy = next((v for v in (read_env_var(f, "MCP_PROXY_TOKEN") for f in self.env_files) if v), None)
        if not existing and legacy:
            self.ui.say("Found MCP_PROXY_TOKEN from the old setup, where agents and the relay shared the Mac's token.")
            if self.ui.yes("Use it as the Mac's token here?", True):
                self.store_secret(env, legacy)
                for f in self.env_files:
                    delete_env_var(f, "MCP_PROXY_TOKEN")
                os.environ.pop("MCP_PROXY_TOKEN", None)
                self.ui.ok(f"moved it to {env}")
                self.ui.warn("Agents had this token, so replace it: rerun the installer on the Mac and answer no to "
                             "keeping its token, then rerun this one and paste the new token.")
                return
        if existing and self.ui.yes(f"Keep the Mac's token already set (ending {existing[-4:]})?", True):
            self.persist_from_shell(env, existing)
            return
        while True:
            token = self.ui.secret("Paste the Mac's token (hidden): ")
            if token:
                self.ui.ok(f"saved in {self.store_secret(env, token)}")
                return
            if self.ui.assume_yes:
                raise InstallError(f"the relay needs the Mac's token: set {env} and rerun")
            self.ui.warn("The relay can't run without it.")

    def setup_server_token(self, mode: Mode, cfg: dict[str, Any]) -> str:
        """The token of this machine's proxy or memory library."""
        from .relay import upstream_token
        from .server import ensure_token

        a = cfg["auth"]
        what = "the proxy" if mode.server == "proxy" else "the memory library"
        env_name = a.get("token_env") or "MCP_PROXY_TOKEN"
        token_file = Path(a.get("token_file") or "~/.config/mcp-proxy/token").expanduser()
        keychain = a.get("keychain_service")
        existing = existing_token(cfg, self.system)
        mac_token = upstream_token(cfg) if mode.server == "memory" else None
        if existing and mac_token and secrets.compare_digest(existing, mac_token):
            self.ui.warn(f"{what.capitalize()} was using the Mac's token; giving it its own.")
            self.rotate_secret(env_name, token_file, keychain)
        elif existing and not self.ui.yes(f"Keep {what}'s token? (No makes a new one; agents using the old one stop "
                                          "working)", True):
            self.rotate_secret(env_name, token_file, keychain)
            self.ui.ok(f"new token for {what}")
        token = ensure_token(cfg)
        if not existing:
            self.ui.ok(f"made a token for {what}")
        return token

    def setup_relay_token(self, cfg: dict[str, Any]) -> str:
        """The relay's own token, for cloud agents."""
        from .relay import RelayTokenError, relay_tokens, upstream_token

        r = cfg["relay"]
        env_name = r.get("token_env") or "MCP_RELAY_TOKEN"
        token_file = Path(r.get("token_file") or "~/.config/mcp-proxy/relay-token").expanduser()
        existing = existing_token(cfg, self.system, "relay")
        mac_token = upstream_token(cfg)
        if existing and mac_token and secrets.compare_digest(existing, mac_token):
            self.ui.warn("The relay was using the Mac's token for agents; giving it its own.")
            self.rotate_secret(env_name, token_file)
        elif existing and not self.ui.yes("Keep the relay's token? (No makes a new one; agents using the old one "
                                          "stop working)", True):
            self.rotate_secret(env_name, token_file)
            self.ui.ok("new token for the relay")
        try:
            inbound, _ = relay_tokens(cfg)
        except RelayTokenError as exc:
            raise InstallError(str(exc)) from exc
        if not existing:
            self.ui.ok("made a token for the relay")
        return inbound

    def rotate_secret(self, env_name: str, token_file: Path, keychain_service: str | None = None) -> str:
        """Replace a token wherever it is read from first: a .env file, the keychain (macOS) or its token file."""
        new = secrets.token_urlsafe(32)
        for path in self.env_files:
            if read_env_var(path, env_name) is not None:
                write_env_var(path, env_name, new)
                os.environ[env_name] = new
                return new
        os.environ.pop(env_name, None)
        if self.system == "mac" and keychain_service:
            self.run(["security", "add-generic-password", "-U", "-s", keychain_service, "-a", "mcp-proxy", "-w", new])
        else:
            write_private(token_file, new + "\n")
        return new

    def harden_permissions(self, cfg: dict[str, Any], mode: Mode) -> None:
        """Owner-only folders and files: keys, tokens, logs that quote requests, the relay queue, the library."""
        logs = self.home / "Library/Logs/mcp-proxy" if self.system == "mac" else None
        relay_dir = Path(cfg["relay"]["db"]).expanduser().parent if mode.relay else None
        library = Path(cfg["memory"]["path"]).expanduser() if mode.memory else None
        file_dirs = [d for d in (self.conf_dir, logs, relay_dir) if d and d.is_dir()]
        for d in file_dirs + ([library] if library and library.is_dir() else []):
            d.chmod(0o700)
        files = [f for f in self.env_files if f.exists()]
        for d in file_dirs:  # the library's own files are covered by its 0700 folder and the server's umask
            files += [f for f in d.iterdir() if f.is_file()]
        for f in files:
            f.chmod(0o600)

    def setup_library(self, cfg: dict[str, Any]) -> None:
        from .memory import Library
        from .memory.sync import SyncError, init_repo

        root = Path(cfg["memory"]["path"]).expanduser()
        remote_name = cfg["memory"]["git"]["remote"]
        current = None
        if (root / ".git").exists():
            r = self.run(["git", "-C", str(root), "remote", "get-url", remote_name])
            current = r.stdout.strip() if r.returncode == 0 else None
        remote: str | None = None
        if current:
            self.ui.ok(f"{self.tilde(root)} is backed up to {current}")
        else:
            self.ui.say("Each night the library is committed to git, and pushed if it has a remote. A private")
            self.ui.say("repo keeps every version and lets you move the library to another machine.")
            gh = bool(self.which("gh")) and self.run(["gh", "auth", "status"]).returncode == 0
            options = ([("github", "create a private GitHub repo now (with gh)")] if gh else []) + [
                ("url", "use a repo URL I already have"),
                ("none", "not now (history stays on this machine)"),
            ]
            choice = self.ui.choose("Back up the library to a private git repo?", options,
                                    "none" if self.ui.assume_yes else ("github" if gh else "none"))
            if choice == "github":
                remote = self.create_github_repo()
            elif choice == "url":
                remote = self.ui.ask("Repo URL (e.g. git@github.com:you/memory-library.git)") or None
            if remote and (not root.exists() or not any(root.iterdir())):
                r = self.run(["git", "clone", remote, str(root)], capture=False)
                if r.returncode == 0:
                    if self.run(["git", "-C", str(root), "rev-parse", "HEAD"]).returncode != 0:  # empty repo
                        branch = cfg["memory"]["git"]["branch"]
                        self.run(["git", "-C", str(root), "symbolic-ref", "HEAD", f"refs/heads/{branch}"])
                else:
                    self.ui.warn("Could not clone it; starting a new library that pushes there.")
                    if root.exists() and not any(root.iterdir()):
                        root.rmdir()
            if remote and remote.startswith("git@"):
                self.ui.say("The nightly push runs without ssh-agent: use an SSH key with no passphrase (a")
                self.ui.say("deploy key with write access to this repo only is safest), or the macOS keychain.")
        try:
            self.ui.ok(init_repo(Library(str(root)), cfg, remote_url=remote))
        except SyncError as exc:
            self.ui.warn(f"git: {exc}")

    def create_github_repo(self) -> str | None:
        name = self.ui.ask("Repo name", "memory-library")
        r = self.run(["gh", "repo", "create", name, "--private",
                      "--description", "Memory library for mcp-proxy (private)"])
        if r.returncode != 0 and "already exists" not in (r.stderr + r.stdout):
            self.ui.warn(f"gh could not create it: {(r.stderr or r.stdout).strip()[:200]}")
            return None
        view = self.run(["gh", "repo", "view", name, "--json", "url", "-q", ".url"])
        if view.returncode != 0 or not view.stdout.strip():
            self.ui.warn("Created the repo, but could not read its URL.")
            return None
        self.run(["gh", "auth", "setup-git"])  # HTTPS pushes use gh's login, so no SSH key is needed
        url = view.stdout.strip() + ".git"
        self.ui.ok(f"private repo {url}")
        return url

    def ask_sync_time(self, state: dict[str, Any]) -> tuple[int, int]:
        env = os.environ.get("MEMORY_SYNC_HOUR")
        default = state.get("sync_time") or (
            f"{int(env):02d}:{int(os.environ.get('MEMORY_SYNC_MINUTE', 15)):02d}" if env else "03:15")
        while True:
            parsed = parse_time(self.ui.ask("Nightly backup time (24-hour HH:MM)", default))
            if parsed:
                return parsed
            self.ui.warn("Use HH:MM, like 03:15.")

    def check_ollama(self, cfg: dict[str, Any]) -> None:
        model = cfg["backends"]["ollama"]["model"]
        self.ui.step("Local model (Ollama)")
        self.ui.say(f"Requests for private servers (Messages, Calendar) run on {model} on this machine.")
        exe = self.which("ollama") or next((p for p in ("/opt/homebrew/bin/ollama", "/usr/local/bin/ollama",
                                                         "/Applications/Ollama.app/Contents/Resources/ollama")
                                            if Path(p).exists()), None)
        if not exe:
            hint = "brew install ollama, or https://ollama.com/download" if self.system == "mac" \
                else "https://ollama.com/download/linux"
            self.ui.warn(f"Ollama isn't installed ({hint}). Then run: ollama pull {model}")
            return
        r = self.run([exe, "list"])
        if r.returncode != 0:
            self.ui.warn(f"Ollama isn't running. Start it (open the app, or `ollama serve`), then: "
                         f"ollama pull {model}")
            return
        names = {line.split()[0] for line in r.stdout.splitlines()[1:] if line.strip()}
        if model in names or f"{model}:latest" in names:
            self.ui.ok(f"{model} is downloaded")
            return
        if self.ui.yes(f"Download {model} now? (a few GB)", True):
            if self.run([exe, "pull", model], capture=False).returncode == 0:
                self.ui.ok(f"{model} is downloaded")
            else:
                self.ui.warn(f"The download failed; try again with: ollama pull {model}")

    def cleanup_legacy(self) -> None:
        if self.system == "mac":
            return
        old = [u for u in LEGACY_SYSTEM_UNITS if (self.legacy_dir / u).exists()]
        if not old:
            return
        self.ui.warn(f"Found services from the old Pi installer: {', '.join(old)}. They use the same port.")
        if self.ui.yes("Stop and remove them now? (uses sudo)", True):
            self.run(["sudo", "systemctl", "disable", "--now", *old], capture=False)
            self.run(["sudo", "rm", "-f", *[str(self.legacy_dir / u) for u in old]], capture=False)
            self.run(["sudo", "systemctl", "daemon-reload"], capture=False)
            self.ui.ok("removed the old services")
        else:
            self.ui.warn("Left them; the new server can't start while mcp-memory.service holds the port.")

    def ensure_linger(self) -> None:
        user = getpass.getuser()
        r = self.run(["loginctl", "show-user", user, "-p", "Linger", "--value"])
        if r.returncode == 0 and r.stdout.strip() == "yes":
            return
        self.ui.say("Without 'linger', your services stop when you log out and don't start at boot.")
        if self.ui.yes(f"Turn it on now? (runs: sudo loginctl enable-linger {user})", True):
            if self.run(["sudo", "loginctl", "enable-linger", user], capture=False).returncode == 0:
                self.ui.ok("services will start at boot")
            else:
                self.ui.warn(f"That failed; run it yourself later: sudo loginctl enable-linger {user}")

    def install_services(self, mode: Mode, sync_time: tuple[int, int], cfg: dict[str, Any]) -> bool:
        """Install this mode's services and remove the others. Returns whether they were started."""
        self.ui.step("Background services")
        self.cleanup_legacy()
        self.harden_permissions(cfg, mode)
        self.ui.ok("keys, tokens, logs and the library are owner-only")
        if self.system == "linux":
            self.ensure_linger()
        available, why = self.services.available()
        if isinstance(self.services, SystemdServices) and available:
            self.services.sandbox = self.services.sandbox_supported()
            if self.services.sandbox:
                self.ui.ok("services run sandboxed (read-only system, private /tmp)")
            else:
                self.ui.warn("This system can't sandbox user services (no unprivileged user namespaces), so they run "
                             "with the basic protections only.")
            self.services.writable = [str(p) for p in (Path(cfg["memory"]["path"]).expanduser(),
                                                       Path(cfg["relay"]["db"]).expanduser().parent)
                                      if not str(p).startswith(str(self.home) + "/")]
        for piece in PIECES:
            if piece not in mode.pieces and self.services.remove(piece):
                self.ui.ok(f"removed the {piece} service (not part of mode {mode.name})")
        for piece in mode.pieces:
            self.services.install(piece, mode, sync_time)
            when = f" (daily at {sync_time[0]:02d}:{sync_time[1]:02d})" if piece == "sync" else ""
            if available:
                self.ui.ok(f"{piece_label(piece, mode)}{when}")
        if not available:
            self.ui.warn(f"No systemd user session here ({why[:120] or 'systemctl --user failed'}).")
            self.ui.say(f"The unit files are in {self.tilde(self.services.dir)}. In a login session, run:")
            units = [f"{SYSTEMD_NAMES[p]}.{'timer' if p == 'sync' else 'service'}" for p in mode.pieces]
            self.ui.say(f"  systemctl --user daemon-reload && systemctl --user enable --now {' '.join(units)}")
        return available

    def wait_healthy(self, port: int, timeout: float = 30) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=2).status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            time.sleep(1)
        return False

    def health_check(self, mode: Mode, cfg: dict[str, Any]) -> None:
        checks = []
        if mode.server:
            checks.append(("server", int(cfg["server"]["port"])))
        if mode.relay:
            checks.append(("relay", int(cfg["relay"]["port"])))
        for piece, port in checks:
            if self.wait_healthy(port):
                self.ui.ok(f"{piece_label(piece, mode)} is up on 127.0.0.1:{port}")
            else:
                self.ui.warn(f"{piece_label(piece, mode)} isn't answering on port {port} yet. "
                             f"Logs: {self.services.log_hint(piece)}")

    def find_tailscale(self) -> str | None:
        app = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
        return self.which("tailscale") or (app if self.system == "mac" and Path(app).exists() else None)

    def tailscale_status(self) -> dict[str, Any] | None:
        exe = self.find_tailscale()
        if not exe:
            return None
        r = self.run([exe, "status", "--json"], timeout=15)
        try:
            return json.loads(r.stdout) if r.returncode == 0 else None
        except json.JSONDecodeError:
            return None

    def tailscale_mac_peers(self) -> list[str]:
        status = self.tailscale_status() or {}
        return [f"https://{p['DNSName'].rstrip('.')}/mcp" for p in (status.get("Peer") or {}).values()
                if p.get("OS") == "macOS" and p.get("DNSName")]

    def setup_tailscale(self, mode: Mode, cfg: dict[str, Any]) -> list[dict[str, str]]:
        self.ui.step("Reach it from the internet (Tailscale)")
        exe = self.find_tailscale()
        status = self.tailscale_status() if exe else None
        if not exe:
            self.ui.warn("Tailscale isn't installed (https://tailscale.com/download). Without it, only this machine "
                         "can connect. Rerun the installer after installing it.")
            return endpoints_for(mode, cfg, None)
        if not status or status.get("BackendState") != "Running":
            self.ui.warn("Tailscale isn't connected. Run `tailscale up`, then rerun the installer.")
            return endpoints_for(mode, cfg, None)
        host = (status.get("Self") or {}).get("DNSName", "").rstrip(".")
        exposure = "public"
        if mode.name in ("both", "proxy"):
            exposure = self.ui.choose("How should agents reach this proxy?", [
                ("tailnet", "tailnet only; a relay on another machine (a Pi) forwards to it"),
                ("public", "public HTTPS with Tailscale Funnel; agents connect straight here"),
                ("skip", "don't change Tailscale now"),
            ], "tailnet")
        if exposure == "skip":
            self.ui.say("Left Tailscale as it is.")
            return endpoints_for(mode, cfg, None)
        commands = tailscale_commands(mode, cfg, exposure)
        self.ui.say("This runs:")
        for c in commands:
            self.ui.say(f"  tailscale {' '.join(c)}")
        if not self.ui.yes("Run them now?", True):
            self.ui.say("Skipped; run them yourself when ready.")
            return endpoints_for(mode, cfg, host, exposure)
        failed = False
        for cmd in commands:
            if "off" in cmd:  # clearing an old Funnel; fails harmlessly when there is none
                self.run([exe, *cmd])
                continue
            r = self.run([exe, *cmd], capture=False)
            if r.returncode != 0:
                if self.system == "linux" and self.ui.yes(
                        f"That failed. If it was a permissions error, allow your user to run tailscale with "
                        f"`sudo tailscale set --operator={getpass.getuser()}`. Do that and retry?", True):
                    self.run(["sudo", exe, "set", f"--operator={getpass.getuser()}"], capture=False)
                    r = self.run([exe, *cmd], capture=False)
                if r.returncode != 0:
                    failed = True
                    self.ui.warn(f"`tailscale {' '.join(cmd)}` failed. Funnel may need turning on for your "
                                 "tailnet (the error above has a link); rerun the installer after.")
        if not failed:
            self.ui.ok(f"{'serving on your tailnet' if exposure == 'tailnet' else 'public'} as {host}")
        return endpoints_for(mode, cfg, host, exposure)

    def link_command(self) -> str:
        """Link `mcp-proxy` into ~/.local/bin. Returns how to run it (bare name only if that folder is on PATH)."""
        target = self.project / "venv/bin/mcp-proxy"
        link = self.home / ".local/bin/mcp-proxy"
        full = self.tilde(target)
        if not target.exists() or (link.exists() and not link.is_symlink()):
            return full  # not installed yet, or someone else's file: leave it
        try:
            link.parent.mkdir(parents=True, exist_ok=True)
            link.unlink(missing_ok=True)
            link.symlink_to(target)
        except OSError:
            return full
        return "mcp-proxy" if str(link.parent) in os.environ.get("PATH", "").split(os.pathsep) else full

    def full_disk_access(self) -> None:
        real = os.path.realpath(self.project / "venv/bin/python")
        self.ui.step("macOS permission for Messages")
        self.ui.say("If you use mac-messages, the proxy needs Full Disk Access. In System Settings > Privacy &")
        self.ui.say("Security > Full Disk Access, click +, press Cmd-Shift-G and paste:")
        self.ui.say(f"  {real}")
        if not self.ui.assume_yes and self.ui.yes("Open that settings page now?", True):
            self.run(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"])

    # ---- top level

    def install(self, mode_name: str | None = None, tailscale: bool = True) -> None:
        self.ui.title(f"mcp-proxy installer ({'macOS' if self.system == 'mac' else 'Linux'})")
        self.ui.say(f"Project: {self.tilde(self.project)}")
        state = self.load_state()
        mode = self.pick_mode(mode_name, state)
        self.conf_dir.mkdir(parents=True, exist_ok=True)
        cfg = self.load_cfg()

        if mode.server:
            self.setup_hackclub_key(cfg, mode)
        upstream = self.ask_upstream(cfg) if mode.relay else None
        library_path = self.ask_library_path(cfg) if mode.memory else None
        msg = write_config(self.config_path, config_updates(mode, library_path, upstream))
        self.ui.ok(msg.replace(str(self.home) + "/", "~/"))
        cfg = self.load_cfg()
        sync_time = (3, 15)
        if mode.memory:
            self.setup_library(cfg)
            sync_time = self.ask_sync_time(state)

        tokens = self.setup_tokens(mode, cfg)
        if mode.server == "proxy":
            self.check_ollama(cfg)
        if self.install_services(mode, sync_time, cfg):
            self.health_check(mode, cfg)
        endpoints = self.setup_tailscale(mode, cfg) if tailscale else endpoints_for(mode, cfg, None)
        if self.system == "mac" and mode.server == "proxy":
            self.full_disk_access()

        self.state_path.write_text(json.dumps({
            "mode": mode.name,
            "project": str(self.project),
            "sync_time": f"{sync_time[0]:02d}:{sync_time[1]:02d}",
            "endpoints": endpoints,
            "updated": datetime.now().isoformat(timespec="seconds"),
        }, indent=2) + "\n")

        command = self.link_command()
        self.ui.title("Done")
        for line in connect_text(endpoints, tokens, command).splitlines():
            self.ui.say(line)
        if command != "mcp-proxy" and (self.home / ".local/bin/mcp-proxy").is_symlink():
            self.ui.say("(Add ~/.local/bin to your PATH to type just `mcp-proxy`.)")
        self.ui.say()
        self.ui.say("Logs:")
        for piece in mode.pieces:
            self.ui.say(f"  {piece_label(piece, mode):<24} {self.services.log_hint(piece)}")

    def uninstall(self) -> None:
        self.ui.title("Removing the mcp-proxy services")
        removed = [p for p in PIECES if self.services.remove(p)]
        link = self.home / ".local/bin/mcp-proxy"
        if link.is_symlink() and Path(os.readlink(link)) == self.project / "venv/bin/mcp-proxy":
            link.unlink()
        self.cleanup_legacy()
        self.ui.ok(f"removed: {', '.join(removed)}" if removed else "no services were installed")
        self.state_path.unlink(missing_ok=True)
        self.ui.say()
        self.ui.say("Left in place (delete them yourself if you want them gone):")
        self.ui.say(f"  config and keys    {self.tilde(self.conf_dir)}")
        self.ui.say("  bearer tokens      " + ("keychain items mcp-proxy-token / mcp-memory-token"
                                              if self.system == "mac" else
                                              f"{self.tilde(self.conf_dir / 'token')}, relay-token, and .env"))
        self.ui.say("  memory library     ~/memory-library (or memory.path in the config)")
        self.ui.say(f"  the code           {self.tilde(self.project)}")
        self.ui.say("  Tailscale          `tailscale serve status` shows what's exposed; "
                    "`tailscale serve reset` clears it")


# --------------------------------------------------------------------------------------------------- connect


def existing_token(cfg: dict[str, Any], system: str, kind: str = "server") -> str | None:
    """The token a server accepts, without creating one. kind: "server" (proxy or library) or "relay"."""
    if kind == "relay":
        r = cfg["relay"]
        token = resolve_secret(r.get("token_env"), None)
        path = Path(r.get("token_file") or "~/.config/mcp-proxy/relay-token").expanduser()
    else:
        a = cfg["auth"]
        token = resolve_secret(a.get("token_env"), a.get("keychain_service") if system == "mac" else None)
        path = Path(a.get("token_file") or "~/.config/mcp-proxy/token").expanduser()
        if system == "mac":
            return token
    if not token and path.exists():
        token = path.read_text().strip() or None
    return token


def connect(config_path: Path | None = None, copy: bool = False, out: Callable[[str], None] = print) -> None:
    inst = Installer(UI(out=out), config_path=config_path)
    state = inst.load_state()
    cfg = inst.load_cfg()
    mode = MODES.get(state.get("mode") or "", MODES["both"])
    endpoints = state.get("endpoints") or endpoints_for(mode, cfg, None)
    tokens = {kind: existing_token(cfg, inst.system, kind) for kind in ("server", "relay")}
    if not state:
        out("(No install found; showing local defaults. Run ./install.sh to set things up.)\n")
    command = "mcp-proxy" if shutil.which("mcp-proxy") else inst.tilde(inst.project / "venv/bin/mcp-proxy")
    out(connect_text(endpoints, tokens, command))
    token = tokens.get(endpoints[0].get("auth", "server"))
    if copy and token:
        for cmd in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
            if shutil.which(cmd[0]):
                subprocess.run(cmd, input=token, text=True, check=False)
                out(f"\nThe token for {endpoints[0]['name']} is on the clipboard.")
                break
        else:
            out("\nNo clipboard tool found (pbcopy, wl-copy, xclip or xsel).")


def main(args: Any) -> None:
    """Entry for `mcp-proxy install`."""
    if not args.yes and not sys.stdin.isatty():
        sys.exit("error: no terminal to ask questions on. Run it in a terminal, or pass --yes (with HCAI_KEY, "
                 "MCP_PROXY_UPSTREAM_TOKEN and RELAY_UPSTREAM_URL set as needed).")
    ui = UI(assume_yes=args.yes)
    inst = Installer(ui, config_path=args.config)
    try:
        if args.uninstall:
            inst.uninstall()
        else:
            inst.install(args.mode, tailscale=not args.no_tailscale)
    except InstallError as exc:
        sys.exit(f"\nerror: {exc}")
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nStopped. Nothing past the last finished step was changed; rerun to pick up where you left off.")

