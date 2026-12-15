"""The guided installer: service files, config and secret handling, and whole runs with stubbed system commands."""

import json
import os
import plistlib
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

from mcp_proxy import config as config_mod
from mcp_proxy import installer as inst_mod
from mcp_proxy.config import DEFAULTS
from mcp_proxy.installer import (
    MODES,
    UI,
    Installer,
    config_updates,
    connect_text,
    endpoints_for,
    launchd_plist,
    normalize_url,
    parse_time,
    read_env_var,
    systemd_units,
    tailscale_commands,
    write_config,
    write_env_var,
)

PROJECT = Path("/opt/mcp proxy")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    saved = dict(os.environ)
    monkeypatch.setattr(config_mod, "ENV_FILES", [])
    for name in ("HCAI_KEY", "MCP_PROXY_TOKEN", "MCP_MEMORY_TOKEN", "MCP_RELAY_TOKEN", "MCP_PROXY_UPSTREAM_TOKEN",
                 "RELAY_UPSTREAM_URL", "MEMORY_SYNC_HOUR", "MEMORY_SYNC_MINUTE"):
        os.environ.pop(name, None)
    yield
    os.environ.clear()
    os.environ.update(saved)


def test_modes_map_to_pieces():
    assert MODES["both"].pieces == ["server", "sync"]
    assert MODES["proxy"].pieces == ["server"]
    assert MODES["library"].pieces == ["server", "sync"]
    assert MODES["relay"].pieces == ["relay"]
    assert MODES["library+relay"].pieces == ["server", "relay", "sync"]


def test_launchd_plists(tmp_path):
    lib = plistlib.loads(launchd_plist("server", MODES["library"], PROJECT, tmp_path))
    assert lib["Label"] == "com.mcp-proxy"
    assert lib["ProgramArguments"] == [str(PROJECT / "venv/bin/python"), "-m", "mcp_proxy", "serve", "--http",
                                       "--memory-only"]
    assert lib["KeepAlive"] and lib["RunAtLoad"]
    assert lib["StandardOutPath"] == str(tmp_path / "Library/Logs/mcp-proxy/proxy.log")
    full = plistlib.loads(launchd_plist("server", MODES["both"], PROJECT, tmp_path))
    assert full["ProgramArguments"][-2:] == ["serve", "--http"]
    sync = plistlib.loads(launchd_plist("sync", MODES["both"], PROJECT, tmp_path, (4, 5)))
    assert sync["Label"] == "com.mcp-proxy.memory-sync"
    assert sync["StartCalendarInterval"] == {"Hour": 4, "Minute": 5}
    assert sync["Umask"] == 0o077
    assert "KeepAlive" not in sync
    relay = plistlib.loads(launchd_plist("relay", MODES["relay"], PROJECT, tmp_path))
    assert relay["ProgramArguments"][-1] == "relay" and relay["Label"] == "com.mcp-proxy.relay"


def test_systemd_units():
    units = systemd_units("server", MODES["library+relay"], PROJECT)
    text = units["mcp-proxy.service"]
    assert f'ExecStart="{PROJECT}/venv/bin/python" -m mcp_proxy serve --http --memory-only' in text
    assert "Restart=always" in text and "WantedBy=default.target" in text
    assert "NoNewPrivileges=yes" in text and "UMask=0077" in text
    assert "ProtectSystem" not in text  # only when the probe says user namespaces work
    sandboxed = systemd_units("server", MODES["library"], PROJECT, sandbox=True, writable=["/data/lib"])
    assert "ProtectSystem=strict" in sandboxed["mcp-proxy.service"]
    assert "ReadWritePaths=%h /data/lib" in sandboxed["mcp-proxy.service"]
    sync = systemd_units("sync", MODES["library"], PROJECT, (4, 5))
    assert set(sync) == {"mcp-proxy-memory-sync.service", "mcp-proxy-memory-sync.timer"}
    assert "Type=oneshot" in sync["mcp-proxy-memory-sync.service"]
    assert "OnCalendar=*-*-* 04:05:00" in sync["mcp-proxy-memory-sync.timer"]
    assert "Persistent=true" in sync["mcp-proxy-memory-sync.timer"]
    assert "ExecStart=/srv/p%%x/venv/bin/python -m mcp_proxy relay" in \
        systemd_units("relay", MODES["relay"], Path("/srv/p%x"))["mcp-proxy-relay.service"]


def test_env_file(tmp_path):
    path = tmp_path / "conf" / ".env"
    write_env_var(path, "HCAI_KEY", "one")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.write_text("# keep me\nOTHER=1\nexport HCAI_KEY=old\nHCAI_KEY=dupe\n")
    write_env_var(path, "HCAI_KEY", "two")
    assert path.read_text() == "# keep me\nOTHER=1\nHCAI_KEY=two\n"
    write_env_var(path, "MCP_PROXY_TOKEN", "t")
    assert read_env_var(path, "MCP_PROXY_TOKEN") == "t" and read_env_var(path, "OTHER") == "1"
    assert read_env_var(path, "MISSING") is None
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_write_config(tmp_path):
    path = tmp_path / "config.yaml"
    assert write_config(path, config_updates(MODES["library"], "~/lib")).startswith("created")
    data = yaml.safe_load(path.read_text())
    assert data == {"server": {"name": "memory-library"},
                    "auth": {"token_env": "MCP_MEMORY_TOKEN", "keychain_service": "mcp-memory-token"},
                    "memory": {"enabled": True, "path": "~/lib"}}
    assert "already up to date" in write_config(path, config_updates(MODES["library"], "~/lib"))
    assert not list(tmp_path.glob("config.yaml.bak-*"))

    path.write_text("# mine\nworker:\n  max_steps: 3\nmemory:\n  path: ~/old\n")
    msg = write_config(path, config_updates(MODES["proxy"]))
    assert "updated" in msg
    data = yaml.safe_load(path.read_text())
    assert data["worker"] == {"max_steps": 3} and data["memory"] == {"path": "~/old", "enabled": False}
    assert data["auth"]["token_env"] == "MCP_PROXY_TOKEN"
    backups = list(tmp_path.glob("config.yaml.bak-*"))
    assert len(backups) == 1 and backups[0].read_text().startswith("# mine")

    assert config_updates(MODES["relay"], upstream_url="https://mac/mcp") == {"relay": {"upstream_url": "https://mac/mcp"}}


def test_small_parsers():
    assert normalize_url("mac.tail.ts.net") == "https://mac.tail.ts.net/mcp"
    assert normalize_url("https://mac.tail.ts.net/") == "https://mac.tail.ts.net/mcp"
    assert normalize_url("http://mac:8765/mcp") == "http://mac:8765/mcp"
    assert parse_time("3:15") == (3, 15) and parse_time("23:59") == (23, 59)
    assert parse_time("24:00") is None and parse_time("noon") is None


def test_tailscale_and_endpoints():
    cfg = DEFAULTS
    assert tailscale_commands(MODES["both"], cfg, "tailnet") == [["funnel", "--https=443", "off"],
                                                                 ["serve", "--bg", "8765"]]
    assert tailscale_commands(MODES["proxy"], cfg, "public") == [["funnel", "--bg", "8765"]]
    assert tailscale_commands(MODES["relay"], cfg) == [["funnel", "--bg", "8766"]]
    assert tailscale_commands(MODES["library+relay"], cfg) == [["funnel", "--bg", "8766"],
                                                               ["funnel", "--bg", "--https=8443", "8765"]]
    pi = endpoints_for(MODES["library+relay"], cfg, "pi.tail.ts.net")
    assert [(e["name"], e["url"]) for e in pi] == [("mcp-proxy", "https://pi.tail.ts.net/mcp"),
                                                   ("memory-library", "https://pi.tail.ts.net:8443/mcp")]
    assert [e["auth"] for e in pi] == ["relay", "server"]
    local = endpoints_for(MODES["relay"], cfg, None)
    assert local == [{"name": "mcp-proxy", "url": "http://127.0.0.1:8766/mcp", "scope": "local", "auth": "relay"}]
    assert endpoints_for(MODES["both"], cfg, "mac.tail.ts.net", "tailnet")[0]["scope"] == "tailnet"


def test_connect_text_gives_each_endpoint_its_own_token():
    eps = endpoints_for(MODES["library+relay"], DEFAULTS, "pi.tail.ts.net")
    text = connect_text(eps, {"server": "lib-tok", "relay": "relay-tok"})
    assert "claude mcp add --transport http memory-library https://pi.tail.ts.net:8443/mcp " \
           '--header "Authorization: Bearer lib-tok"' in text
    blob = text[text.index("{"):text.rindex("}") + 1]
    servers = json.loads(blob)["mcpServers"]
    assert servers["mcp-proxy"] == {"type": "http", "url": "https://pi.tail.ts.net/mcp",
                                    "headers": {"Authorization": "Bearer relay-tok"}}
    assert servers["memory-library"]["headers"]["Authorization"] == "Bearer lib-tok"


def test_connect_text_for_a_mac_behind_a_relay():
    eps = endpoints_for(MODES["proxy"], DEFAULTS, "mac.tail.ts.net", "tailnet")
    text = connect_text(eps, {"server": "mac-tok"})
    assert "MCP_PROXY_UPSTREAM_TOKEN" in text and "mac-tok" in text
    assert "claude mcp add" not in text  # agents go through the relay, not straight to the Mac


# ---- whole runs, with every system command stubbed


class FakeRun:
    def __init__(self, linger="yes", systemd=True, userns=True):
        self.calls: list[list[str]] = []
        self.linger = linger
        self.systemd = systemd
        self.userns = userns

    def __call__(self, cmd, capture=True, timeout=None):
        self.calls.append(list(cmd))
        out, code = "", 0
        if cmd[:2] == ["systemctl", "--user"] and not self.systemd:
            code = 1
        elif cmd[0] == "systemd-run":
            code = 0 if self.userns else 1
        elif cmd[0] == "loginctl":
            out = self.linger + "\n"
        elif cmd[0] in ("gh", "tailscale") or cmd[:2] == ["git", "clone"]:
            code = 1
        elif cmd[:2] == ["git", "-C"]:
            return subprocess.run(cmd, capture_output=True, text=True)
        return subprocess.CompletedProcess(cmd, code, out, "")

    def ran(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]


class Answers:
    """Answers prompts by substring; anything else gets the default (empty input)."""

    def __init__(self, answers=None, secrets=None):
        self.answers = answers or {}
        self.secrets = list(secrets or [])
        self.prompts: list[str] = []

    def inp(self, prompt):
        self.prompts.append(prompt)
        for key, value in self.answers.items():
            if key in prompt:
                return value
        return ""

    def secret(self, prompt):
        self.prompts.append(prompt)
        return self.secrets.pop(0) if self.secrets else ""


def make(tmp_path, answers, run, system="linux"):
    home = tmp_path / "home"
    venv_bin = tmp_path / "proj/venv/bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    (venv_bin / "mcp-proxy").touch()
    conf = home / ".config/mcp-proxy"
    conf.mkdir(parents=True)
    # Point the token file inside the test home; the installer keeps keys it didn't set.
    (conf / "config.yaml").write_text(
        f"auth:\n  token_file: {conf / 'token'}\n"
        f"relay:\n  token_file: {conf / 'relay-token'}\n  db: {home / '.local/share/mcp-proxy/relay.db'}\n")
    out: list[str] = []
    ui = UI(inp=answers.inp, secret=answers.secret, out=out.append, color=False)
    inst = Installer(ui, system=system, home=home, project=tmp_path / "proj", config_path=conf / "config.yaml",
                     run=run, which=lambda name: None, legacy_dir=tmp_path / "etc")
    inst.wait_healthy = lambda port, timeout=30: True
    inst.probe_health = lambda url: None
    return inst, out, conf


def test_library_install_on_linux(tmp_path, monkeypatch):
    monkeypatch.setenv("HCAI_KEY", "hc-key-1234")
    run = FakeRun(linger="no")
    lib = tmp_path / "lib"
    answers = Answers({"Library folder": str(lib), "Nightly backup time": "4:05"})
    inst, out, conf = make(tmp_path, answers, run)
    inst.install("library", tailscale=False)

    units = inst.home / ".config/systemd/user"
    assert "--memory-only" in (units / "mcp-proxy.service").read_text()
    assert "OnCalendar=*-*-* 04:05:00" in (units / "mcp-proxy-memory-sync.timer").read_text()
    assert not (units / "mcp-proxy-relay.service").exists()
    assert run.ran("systemctl", "--user", "enable", "--now", "mcp-proxy.service")
    assert run.ran("systemctl", "--user", "enable", "--now", "mcp-proxy-memory-sync.timer")
    assert run.ran("sudo", "loginctl", "enable-linger")  # linger was off and the default is yes
    assert "ProtectSystem=strict" in (units / "mcp-proxy.service").read_text()  # the probe said it works
    assert stat.S_IMODE(conf.stat().st_mode) == 0o700 and stat.S_IMODE(lib.stat().st_mode) == 0o700

    cfg = yaml.safe_load((conf / "config.yaml").read_text())
    assert cfg["memory"] == {"enabled": True, "path": str(lib)}
    assert cfg["server"]["name"] == "memory-library" and cfg["auth"]["token_env"] == "MCP_MEMORY_TOKEN"
    assert cfg["auth"]["token_file"] == str(conf / "token")  # kept
    assert (lib / ".git").exists()

    token = (conf / "token").read_text().strip()
    assert token and stat.S_IMODE((conf / "token").stat().st_mode) == 0o600
    state = json.loads((conf / "install.json").read_text())
    assert state["mode"] == "library" and state["sync_time"] == "04:05"
    assert state["endpoints"][0]["url"] == "http://127.0.0.1:8765/mcp"
    joined = "\n".join(out)
    assert token in joined and "claude mcp add --transport http memory-library" in joined
    # `mcp-proxy` is linked into ~/.local/bin (not on PATH here, so the full path is shown)
    link = inst.home / ".local/bin/mcp-proxy"
    assert link.is_symlink() and os.readlink(link) == str(tmp_path / "proj/venv/bin/mcp-proxy")
    assert "Show this again any time with: " + str(tmp_path / "proj/venv/bin/mcp-proxy") + " connect" in joined
    # The Hack Club key came from the shell, which the services never see, so it was saved for them
    assert any("Keep it?" in p for p in answers.prompts)
    assert read_env_var(conf / ".env", "HCAI_KEY") == "hc-key-1234"


def test_relay_keeps_the_macs_token_and_gives_agents_its_own(tmp_path):
    run = FakeRun(userns=False)
    answers = Answers({"Mac proxy URL": "mac.tail.ts.net"}, secrets=["", "mac-token-abcd"])
    inst, out, conf = make(tmp_path, answers, run)
    inst.install("relay", tailscale=False)

    env = conf / ".env"
    assert read_env_var(env, "MCP_PROXY_UPSTREAM_TOKEN") == "mac-token-abcd"
    assert read_env_var(env, "MCP_PROXY_TOKEN") is None
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    relay_token = (conf / "relay-token").read_text().strip()
    assert relay_token and relay_token != "mac-token-abcd"
    cfg = yaml.safe_load((conf / "config.yaml").read_text())
    assert cfg["relay"]["upstream_url"] == "https://mac.tail.ts.net/mcp"
    assert "server" not in cfg and "memory" not in cfg
    units = inst.home / ".config/systemd/user"
    relay_unit = (units / "mcp-proxy-relay.service").read_text()
    assert "NoNewPrivileges=yes" in relay_unit and "ProtectSystem" not in relay_unit  # no user namespaces
    assert not (units / "mcp-proxy.service").exists()
    joined = "\n".join(out)
    assert not any("Hack Club" in line for line in out)  # the relay makes no model calls
    assert relay_token in joined and "mac-token-abcd" not in joined  # agents never see the Mac's token
    assert any("can't sandbox" in line for line in out)


def test_unattended_relay_saves_the_macs_token_from_the_shell(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_PROXY_UPSTREAM_TOKEN", "mac-from-shell")
    monkeypatch.setenv("RELAY_UPSTREAM_URL", "https://mac.tail.ts.net/mcp")
    inst, out, conf = make(tmp_path, Answers(), FakeRun())
    inst.ui.assume_yes = True
    inst.install("relay", tailscale=False)
    assert read_env_var(conf / ".env", "MCP_PROXY_UPSTREAM_TOKEN") == "mac-from-shell"
    assert yaml.safe_load((conf / "config.yaml").read_text())["relay"]["upstream_url"] == "https://mac.tail.ts.net/mcp"


def test_old_shared_token_on_the_pi_is_moved(tmp_path, monkeypatch):
    monkeypatch.setenv("HCAI_KEY", "k")
    run = FakeRun()
    inst, out, conf = make(tmp_path, Answers({"Library folder": str(tmp_path / "lib"),
                                              "Mac proxy URL": "mac.tail.ts.net"}), run)
    write_env_var(conf / ".env", "MCP_PROXY_TOKEN", "old-shared")
    (conf / "token").write_text("old-shared\n")  # the library had been given the Mac's token too
    inst.install("library+relay", tailscale=False)

    env = conf / ".env"
    assert read_env_var(env, "MCP_PROXY_UPSTREAM_TOKEN") == "old-shared"
    assert read_env_var(env, "MCP_PROXY_TOKEN") is None
    library_token = (conf / "token").read_text().strip()
    relay_token = (conf / "relay-token").read_text().strip()
    assert len({library_token, relay_token, "old-shared"}) == 3
    assert any("replace it" in line for line in out)


def test_switching_modes_removes_unused_services(tmp_path, monkeypatch):
    monkeypatch.setenv("HCAI_KEY", "k")
    monkeypatch.setenv("MCP_PROXY_TOKEN", "t")
    run = FakeRun()
    inst, out, conf = make(tmp_path, Answers({"Library folder": str(tmp_path / "lib")}), run)
    units = inst.home / ".config/systemd/user"
    units.mkdir(parents=True)
    (units / "mcp-proxy-relay.service").write_text("old")
    (units / "mcp-proxy-memory-sync.timer").write_text("old")
    (units / "mcp-proxy-memory-sync.service").write_text("old")
    inst.install("proxy", tailscale=False)
    assert not (units / "mcp-proxy-relay.service").exists()
    assert not (units / "mcp-proxy-memory-sync.timer").exists()
    assert "--memory-only" not in (units / "mcp-proxy.service").read_text()
    assert run.ran("systemctl", "--user", "disable", "--now", "mcp-proxy-relay.service")
    assert yaml.safe_load((conf / "config.yaml").read_text())["memory"]["enabled"] is False


def test_without_systemd_the_units_are_still_written(tmp_path, monkeypatch):
    monkeypatch.setenv("HCAI_KEY", "k")
    run = FakeRun(systemd=False)
    inst, out, conf = make(tmp_path, Answers({"Library folder": str(tmp_path / "lib")}), run)
    inst.install("library", tailscale=False)
    assert (inst.home / ".config/systemd/user/mcp-proxy.service").exists()
    assert not run.ran("systemctl", "--user", "enable")
    assert any("No systemd user session" in line for line in out)


def test_new_hackclub_key_is_checked_and_saved(tmp_path, monkeypatch):
    async def fake_check(cfg, key):
        return (key == "good-key"), "nope"

    monkeypatch.setattr(inst_mod, "check_hackclub_key", fake_check)
    answers = Answers({"Library folder": str(tmp_path / "lib")}, secrets=["bad-key", "good-key"])
    inst, out, conf = make(tmp_path, answers, FakeRun())
    inst.install("library", tailscale=False)
    assert read_env_var(conf / ".env", "HCAI_KEY") == "good-key"
    assert any("Try another key?" in p for p in answers.prompts)


def test_legacy_pi_units_are_offered_for_removal(tmp_path, monkeypatch):
    monkeypatch.setenv("HCAI_KEY", "k")
    run = FakeRun()
    inst, out, conf = make(tmp_path, Answers({"Library folder": str(tmp_path / "lib")}), run)
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/mcp-memory.service").write_text("old")
    inst.install("library", tailscale=False)
    assert run.ran("sudo", "systemctl", "disable", "--now", "mcp-memory.service")


def test_uninstall_removes_services_and_keeps_config(tmp_path):
    run = FakeRun()
    inst, out, conf = make(tmp_path, Answers(), run)
    units = inst.home / ".config/systemd/user"
    units.mkdir(parents=True)
    for name in ("mcp-proxy.service", "mcp-proxy-relay.service"):
        (units / name).write_text("x")
    (conf / "install.json").write_text("{}")
    link = inst.home / ".local/bin/mcp-proxy"
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path / "proj/venv/bin/mcp-proxy")
    inst.uninstall()
    assert not list(units.iterdir()) and not link.is_symlink()
    assert (conf / "config.yaml").exists() and not (conf / "install.json").exists()


def test_tailscale_exposes_pi(tmp_path, monkeypatch):
    monkeypatch.setenv("HCAI_KEY", "k")
    monkeypatch.setenv("MCP_PROXY_UPSTREAM_TOKEN", "mac")

    class TS(FakeRun):
        def __call__(self, cmd, capture=True, timeout=None):
            if cmd[0] == "tailscale":
                self.calls.append(list(cmd))
                status = {"BackendState": "Running", "Self": {"DNSName": "pi.tail.ts.net."},
                          "Peer": {"a": {"DNSName": "mac.tail.ts.net.", "OS": "macOS"}}}
                return subprocess.CompletedProcess(cmd, 0, json.dumps(status), "")
            return super().__call__(cmd, capture, timeout)

    run = TS()
    inst, out, conf = make(tmp_path, Answers({"Library folder": str(tmp_path / "lib")}), run)
    inst.which = lambda name: "tailscale" if name == "tailscale" else None
    inst.install("library+relay")
    # The Mac seen on the tailnet is the default upstream
    assert yaml.safe_load((conf / "config.yaml").read_text())["relay"]["upstream_url"] == "https://mac.tail.ts.net/mcp"
    assert run.ran("tailscale", "funnel", "--bg", "8766")
    assert run.ran("tailscale", "funnel", "--bg", "--https=8443", "8765")
    urls = [e["url"] for e in json.loads((conf / "install.json").read_text())["endpoints"]]
    assert urls == ["https://pi.tail.ts.net/mcp", "https://pi.tail.ts.net:8443/mcp"]
