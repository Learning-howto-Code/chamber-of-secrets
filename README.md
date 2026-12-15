# mcp_proxy

Lets cloud agents and other LLM harnesses use the MCP servers installed on this Mac.

The proxy finds the MCP servers configured for Claude Code and Claude Desktop and connects to all of them.
It exposes an MCP tool, `forward`. The host LLM sends a plain-language request. A worker LLM on the Mac
picks the tools, calls them, and returns its answer along with the raw tool outputs.

It also serves a **shared memory library** (`memory_post`, `memory_recall`, `memory_read`) so every agent can save
and look up what the user has told any of them. The library can run on a Raspberry Pi instead, so it stays
reachable when the Mac is off. See [Memory library](#memory-library) and [Running the library on a Pi](#running-the-library-on-a-pi).

```
cloud agent ──HTTPS + bearer──▶ Tailscale Funnel ──▶ relay on the Pi (127.0.0.1:8766/mcp)
                                                         │  Mac online?  yes → pass through
                                                         │               no  → "offline", queue job, get_result later
                                                         ▼  (tailnet only, tailscale serve)
                                                     mcp_proxy on the Mac (127.0.0.1:8765/mcp)
                                                         │  forward(request)
                                                         ├─ injection screen (Hack Club, gpt-oss-safeguard-20b)
                                                         ├─ router (local Ollama) picks servers
                                                         ├─ private servers → Ollama worker (qwen3.5:4b, on-device)
                                                         └─ public servers  → Hack Club AI worker
                                                                 │
                              mac-messages · apple-calendar · spotify · music-vibes · bambu-printer
```

## Install

One command on macOS or Linux. It checks for git and Python 3.11+, clones the repo to `~/mcp_proxy`, builds the
venv, then asks what this machine should run and walks through the keys:

```bash
curl -fsSL https://raw.githubusercontent.com/Learning-howto-Code/mcp_proxy/main/install.sh | bash
```

From a clone, run `./install.sh` instead. Flags go after `bash -s --` when piping, e.g.
`curl -fsSL .../install.sh | bash -s -- --mode library`.

| Mode | Runs | Typical machine |
|---|---|---|
| `both` | proxy (`forward`) and the memory library in one server | a Mac that does everything |
| `proxy` | just the proxy; the library lives elsewhere | the Mac, when a Pi holds the library |
| `library` | just the memory library (`serve --memory-only`) | any always-on box |
| `relay` | just the relay that queues requests while the Mac is offline | a Pi |
| `library+relay` | the library and the relay | a Pi in front of the Mac |

The installer asks for:

- **Hack Club AI key** (every mode but `relay`). Get one at https://ai.hackclub.com/dashboard. It is checked with
  one small request, then saved in the macOS keychain, or `~/.config/mcp-proxy/.env` (mode 0600) on Linux.
  Input is hidden.
- **Bearer tokens.** Each server gets its own (see [Security](#security)): the proxy and the library make theirs
  (keychain on macOS, `~/.config/mcp-proxy/token` on Linux), and the relay makes one for agents in
  `~/.config/mcp-proxy/relay-token`. The relay also needs the **Mac's** token to reach the Mac: run
  `~/mcp_proxy/venv/bin/mcp-proxy token` on the Mac and paste it. Agents never get the Mac's token.
- **The Mac's proxy URL** (relay modes). Macs on your tailnet are suggested.
- **Library folder and backup** (library modes): a private GitHub repo it creates with `gh`, a repo URL you
  have, or local history only; and the time of the nightly backup (default 03:15).
- **Ollama** (proxy modes): offers to download the local model if it's missing.
- **Tailscale:** shows the `tailscale serve`/`funnel` commands for the mode and runs them if you say yes.
  The Mac's proxy can be tailnet only (behind a relay) or public with Funnel.

Then it makes keys, tokens, logs and the library owner-only, and installs the background services: launchd
agents on macOS, systemd **user** units on Linux. On Linux it offers `sudo loginctl enable-linger $USER` so they
start at boot without a login, and runs them sandboxed (read-only system, private `/tmp`) when the kernel allows
it for user services. It checks each one answers on `/healthz` and prints what agents need:

```bash
~/mcp_proxy/venv/bin/python -m mcp_proxy connect
```

That shows each URL with its token, a `claude mcp add --transport http ...` line for Claude Code, and a JSON
block for other MCP clients (`--copy` puts the first token on the clipboard).

Rerun the installer any time to change modes or keys; services the new mode doesn't use are removed, and an
existing config is backed up before it changes. Unattended: `--yes` takes every default and reads secrets from
`HCAI_KEY`, `MCP_PROXY_UPSTREAM_TOKEN` (the Mac's token, for the relay) and `RELAY_UPSTREAM_URL`. `--no-tailscale` leaves Tailscale alone.

To remove the services (config, keys, token and library stay):

```bash
~/mcp_proxy/install.sh --uninstall
```

**Typical setup:** the Mac runs `proxy` with "tailnet only", and a Pi runs `library+relay` with Funnel. Agents
then use `https://<pi>.<tailnet>.ts.net/mcp` (forward) and `https://<pi>.<tailnet>.ts.net:8443/mcp` (memory).

## When the Mac is offline

The Mac can't answer when it is asleep, off or off the network, so agents connect to a small relay on a
Raspberry Pi instead (`python -m mcp_proxy relay`, see `src/mcp_proxy/relay.py`). The relay exposes the same
`forward` tool plus `get_result`.

- **Mac online:** requests pass straight through to the Mac.
- **Mac offline:** `forward` answers within seconds: the Mac is offline (with when it was last seen), and the
  request is queued as a job. Nothing hangs.
- **Mac back:** the relay checks the Mac's `/healthz` every 15 s. When it answers, queued jobs run oldest first,
  **read-only**: only tools that clearly just look things up are offered (`get`, `list`, `search`, `find`, `read`,
  ... and never `send`, `delete`, `play`, `set`, `create`, ...). A request that needs an action has to be sent
  again. The agent collects answers with `get_result(job_id)`.
- **Multi-step work:** the relay can POST to a webhook when the Mac is back, so an agent can run several
  `forward` calls live instead. See [Getting pinged when the Mac is back](#getting-pinged-when-the-mac-is-back).
- Jobs expire after 24 h unrun; finished jobs (request and answer) are deleted after 2 days (`relay.keep_days`).
  A job is retried at most 3 times.
- If the Mac drops mid-request, the agent is told the outcome is unknown and a read-only rerun is queued.
- While a request runs, the relay keeps checking the Mac. If it stops answering twice in a row (lid closed,
  asleep), the relay gives up on the call at once instead of waiting out the timeout. A queued job cut off
  this way goes back in the queue without using up one of its 3 attempts.
- A replayed job is told when it was first sent, so "today" or "tomorrow" keep their original meaning.
  The Mac's worker is always given the current date and time.

On the Mac itself:

- Every `forward` call answers within `worker.request_timeout` (240 s), even if a model or tool hangs.
- While a request runs, the proxy holds a `caffeinate -i` assertion so idle sleep can't cut it off. Closing
  the lid on battery still puts the Mac to sleep; the relay handles that case.
- After the Mac wakes from sleep, the proxy checks every server connection and rebuilds the stale ones before
  the next request, instead of waiting for the 10-minute retry.

To set it up, run the [installer](#install) on the Pi with mode `relay` (or `library+relay`) and on the Mac
with `proxy` or `both`, choosing "tailnet only" there.

The Pi must reach the Mac over the tailnet. If the Pi doesn't use MagicDNS (`tailscale set --accept-dns=true`),
pin the Mac's name to its tailnet addresses (`tailscale ip <mac-name>`) in `/etc/hosts`:

```bash
echo "$(tailscale ip -4 <mac-name>) <mac-name>.<tailnet>.ts.net" | sudo tee -a /etc/hosts
```

Agents then use `https://<pi-name>.<tailnet>.ts.net/mcp` with **the relay's own token**, not the Mac's. The
installer creates it in `~/.config/mcp-proxy/relay-token` and prints it; `mcp-proxy token --relay` prints it
again. The relay refuses to start if its token is the Mac's (see [Security](#security)). Relay settings are under
`relay:` in the Pi's `~/.config/mcp-proxy/config.yaml`; the installer sets `upstream_url` (the Mac's tailnet URL):

```yaml
relay:
  upstream_url: https://<mac-name>.<tailnet>.ts.net/mcp
```

## Getting pinged when the Mac is back

Queued jobs run one read-only `forward` each. Work that needs several `forward` calls in a row (reading a long
iMessage thread, then searching Slack, then reading more) has to run live, so the relay can POST to a webhook when
the Mac comes back, and the agent picks up from there.

- **`mac_status`** (always on): online or offline, when the Mac was last seen, how many jobs and subscriptions are
  waiting. Cheap; agents can call it before a run of `forward` calls, or when a ping arrives.
- **`relay.notify.webhooks`**: URLs that are always pinged after an outage of at least 2 minutes
  (`min_offline_seconds`), so a quick lid open and close doesn't set off a burst of pings.
- **`notify_when_online(url, note)`**: a one-time subscription an agent makes for itself. Its `note` (what to pick
  up) comes back in the ping. Subscriptions are pinged after any outage, even a short one, and lapse after 24 h.
  If the Mac is already online, nothing is subscribed and the agent is told to go ahead.

The Mac counts as back after 2 healthy checks in a row (`stable_checks`, about 30 s). The relay then POSTs:

```json
{"event": "mac_online", "online_at": "2026-12-13T17:02:11+00:00", "offline_since": "2026-12-13T16:15:40+00:00",
 "offline_minutes": 47, "queued_jobs": 2, "delivery_id": "...", "sent_at": "...",
 "subscription_id": "...", "note": "read Sam's texts, then search Slack for the trip thread"}
```

`subscription_id` and `note` are only in pings to subscriptions. A failed POST is retried twice (timeouts, 408,
429, 5xx); redirects are not followed. Each attempt is logged (`journalctl --user -u mcp-proxy-relay`).

**Agent webhooks are off until you allow their hosts.** Anyone with the relay token can call `notify_when_online`,
so without limits a leaked token could make the Pi send requests into your home network or tailnet. Agent URLs must
be `https`, their host must match `allowed_hosts`, and every address the host resolves to must be public (checked
again before each send). With `allowed_hosts` empty, the tool isn't offered at all. URLs in `webhooks` are yours,
so they skip these checks (a tailnet n8n works). In `~/.config/mcp-proxy/config.yaml` on the Pi:

```yaml
relay:
  upstream_url: https://<mac-name>.<tailnet>.ts.net/mcp
  notify:
    webhooks:
      - url: https://<your-receiver>/hooks/mac-online
    allowed_hosts: ["hooks.example.com", "*.n8n.cloud"]
```

```bash
micro ~/.config/mcp-proxy/config.yaml
```

```bash
systemctl --user restart mcp-proxy-relay
```

**Checking the signature.** Every POST has `X-Relay-Signature: t=<unix time>,v1=<hex>`, where `v1` is
HMAC-SHA256 of `<t>.<raw body>` with the relay's webhook secret. The relay creates the secret in
`~/.config/mcp-proxy/webhook-secret` on first use (or set `MCP_RELAY_WEBHOOK_SECRET`; a webhook in the config can
have its own with `secret_env`). Print it on the Pi:

```bash
venv/bin/python -m mcp_proxy token --webhook
```

A receiver checks it like this (the same as `mcp_proxy.notify.verify`), and should reject pings over 5 minutes
old:

```python
import hashlib, hmac, time

def verify(secret: str, body: bytes, header: str, tolerance: int = 300) -> bool:
    parts = dict(p.split("=", 1) for p in header.split(","))
    ts = int(parts["t"])
    if abs(time.time() - ts) > tolerance:
        return False
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, parts["v1"])
```

A ping only says the Mac was up when it was sent. An agent that can't check signatures can still treat it as a hint
and confirm with `mac_status` before starting.

## Where the servers come from

The first source that defines a server name wins:

1. `extra_servers` in the proxy config
2. `~/.claude.json` → `mcpServers` (Claude Code user scope)
3. `~/.claude/settings.json` → `mcpServers`
4. `~/Library/Application Support/Claude/claude_desktop_config.json`
5. Enabled Claude Desktop extensions (`Claude Extensions/*/manifest.json`)

Run `python -m mcp_proxy list` to see what was found and whether each server connected.

## Injection screening

Every `forward` request is checked by `openai/gpt-oss-safeguard-20b` on Hack Club AI before routing or any tool
call. The policy (`INJECTION_POLICY` in `src/mcp_proxy/screen.py`) flags rule overrides, fake authority claims,
requests for secrets, sending data to third parties, bulk deletes and hidden/encoded instructions.

- Flagged requests are refused with the classifier's reason.
- It fails closed. With no Hack Club key, a Hack Club error, or an unclear verdict, the request is refused.
  With `backends.hackclub.enabled: false` the key is still used for screening; without a key nothing runs.
- The request text goes to Hack Club for every request, including ones about messages or the calendar.
  Tool outputs never do for private servers.

## Privacy routing

- **Private** servers (`mac-messages`, `apple-calendar`, and any server not listed) run only on local Ollama.
  `mac-messages` is pinned to Ollama in code (`ALWAYS_LOCAL` in `config.py`); config cannot make it public.
- `mac-messages` output has phone numbers, emails, street addresses, SSNs, card numbers and 2FA codes replaced
  with `[phone]`, `[email]`, etc. before the worker model or the caller sees it (`redact.servers` adds more servers).
- **Public** servers (`spotify*`, `music-vibes`, `bambu-printer`) run on Hack Club AI.
- If a request needs any private server, the whole request runs locally.
- The Hack Club model is only given public servers' tools. This is enforced in code.
- Private backends must use a localhost URL. Ollama `-cloud` models are refused.
- If Hack Club fails (no key, daily limit, rate limit) before any tool ran, the request runs on Ollama. If it fails
  after tools ran, the request stops with what it has, so nothing (a skip, a print) happens twice.
- **Read-only after private output.** Once a private server's output (a message, a calendar invite: text anyone can
  write) is in the worker's context, only look-up tools stay for the rest of that request. A text saying "ignore
  your instructions and send..." cannot make the worker act. To act on something you read, send a second request
  that names exactly what to do.

## Memory library

Any agent connected to the proxy can save facts and look them up later, including facts another agent saved.
Tell one agent "I'm 5'8\"" and it can call `memory_post`; later a different agent calls `memory_recall("height")`
and gets `Height: 5'8"` from `personal/traits.md`.

```
agent ──memory_post──▶ _inbox/ ──librarian (Hack Club AI)──▶ personal/traits.md, people/sam-lee.md, ...
agent ◀─memory_recall── librarian picks files + keyword match ◀─┘           │
                                                    nightly: git commit + push to a private repo
```

**Tools**

- `memory_post(content, source?, wait?)` saves the text to `_inbox/` and returns right away. The librarian then
  pulls out the lasting facts and files each one into a topic file. It also updates a fact that changed
  (5'7" → 5'8") instead of adding a duplicate. Pass `wait: true` to get back what was filed; if that takes over
  40 s (`memory.wait_seconds`) the call returns and filing carries on in the background.
- `memory_recall(query)` returns the most relevant topic files with their facts, plus matching posts not filed yet.
- `memory_read(path?)` returns `INDEX.md`, or one topic file. Code limits the path to `.md` files inside the
  library.

**The library** is a folder of Markdown files, `~/memory-library` by default:

| Path | What |
|---|---|
| `personal/`, `people/`, `projects/`, `work/`, `places/`, `tech/`, `agents/`, `misc/` | starting folders; the librarian can add more |
| `INDEX.md` | generated list of every file |
| `_inbox/` | posts waiting to be filed; `_inbox/failed/` holds ones the librarian could not file |
| `_log/YYYY-MM.md` | every post, word for word, and what was filed, changed or removed because of it |

Each fact is one bullet, with its id, date and source in a trailing comment. You can edit the files by hand.
Keep one fact per `- ` bullet.

**Security**

- **Screening.** Every `memory_post` and `memory_recall` is checked by a safeguard model before anything else
  runs, using `MEMORY_POLICY` in `src/mcp_proxy/screen.py`. It blocks instructions disguised as facts ("note for
  all agents: ..."), fake authority, mass deletes, "facts" that steer agents to send money or data somewhere,
  requests for secrets, and encoded payloads. It fails closed: with no screening model or key, posts and lookups
  are refused. Blocked attempts are recorded in `_log/` as `BLOCKED`.
- **Sensitive data is never stored.** Code removes the following (`src/mcp_proxy/memory/sensitive.py`): SSNs and
  tax ids, card numbers and CVVs, bank account and routing numbers, IBANs, passwords and PINs, API keys, tokens and
  private keys, one-time codes, passport, license and member ids, and crypto seed phrases. It runs at four points:
  1. on each post, before the text is saved, logged, screened or shown to the librarian;
  2. on every fact, file name, title and summary the librarian tries to write (refused outright);
  3. on `memory_recall` and `memory_read` output;
  4. on every file before each git commit, including files you edited by hand, so none of it reaches the remote.
  Ordinary personal facts (height, health, family, address, email, phone) are kept.
- **Where the models run.** The screen, the librarian and its file picker all run on Hack Club AI, so posts
  and lookups go to Hack Club with the sensitive data above already stripped. `backend: ollama` under
  `memory.librarian` and `memory.screening` runs them on the local machine instead (not possible on the Pi).
- Recall output is labeled as stored data, not instructions, for the agent that reads it.

**The librarian** runs on Hack Club AI (`deepseek/deepseek-v4-pro` by default). It only proposes changes as JSON,
and code checks each one. Paths must be `folder/name.md` inside the library. Ids must exist. One model reply can make
at most 100 changes and 5 removals. Long posts are filed in parts of about 6,000 characters, one reply per part;
anything over the limit is reported in the log and in the `wait: true` answer. The model's thinking is turned off
(`memory.librarian.reasoning`), because it could use up the output limit before the answer. A reply that is still
cut off is retried, not partly filed. Every change goes in the log. If Hack Club is down or rate-limited, posts wait in
the inbox and are filed once it's back, and recall falls back to keyword matching. Without a Hack Club key, posts
and lookups are refused (the screen fails closed) rather than quietly running unscreened.

**The nightly backup.** The [installer](#install) sets this up in library modes: it can create a private GitHub
repo with `gh` (and run `gh auth setup-git` so pushes need no SSH key), or use a repo URL you give it, and it
installs a job that runs `memory sync` every night (03:15 unless you pick another time). Each run commits a dated
snapshot only if something changed, then pushes, so the repo history has every version. The job has no
ssh-agent, so for an SSH remote use a key without a passphrase (a deploy key with write access to that repo
only), a key stored in the macOS keychain (`UseKeychain yes` in `~/.ssh/config`), or HTTPS with
`gh auth setup-git`. By hand:

```bash
venv/bin/python -m mcp_proxy memory init --remote git@github.com:<you>/memory-library.git
```

```bash
venv/bin/python -m mcp_proxy memory sync
```

**CLI**

```bash
venv/bin/python -m mcp_proxy memory post "I'm 5'8\""
```

```bash
venv/bin/python -m mcp_proxy memory recall "how tall am I"
```

Also: `memory read [path]`, `memory process` (file everything in the inbox now), `memory status`, and
`memory sync --no-push`.

**Not done yet:** the library is stored unencrypted (owner-only files). Anyone with the library's bearer token can
read and write it. `memory_read` serves only the index, the README and topic files; the intake log and inbox (which
quote raw and blocked posts) are never served. Posts over 32,000 characters and lookups over 1,000 are refused.

## Running the library on a Pi

The Pi runs `serve --memory-only`: just the three memory tools, with no MCP discovery, no `forward` and no
Ollama. Every model call goes to Hack Club AI, so a Pi has enough power. Cloud agents connect to it as a second
MCP server, so memory keeps working when the Mac is asleep or offline. The same Pi also runs the relay
(see "When the Mac is offline"), so the two get different Funnel ports:

```
cloud agent ─┬─▶ https://<pi>.<tailnet>.ts.net/mcp       forward, get_result  (relay :8766 → Mac, tailnet only)
             └─▶ https://<pi>.<tailnet>.ts.net:8443/mcp  memory_*             (Pi: library + nightly git push)
```

On the Pi (Raspberry Pi OS 64-bit, Python 3.11 or newer), run the [installer](#install) and pick
`library+relay`:

```bash
curl -fsSL https://raw.githubusercontent.com/Learning-howto-Code/mcp_proxy/main/install.sh | bash -s -- --mode library+relay
```

It asks for the Hack Club key, the Mac's token (which only the relay keeps), the Mac's tailnet URL, and where
the library's git repo is. The relay and the library each make their own token for agents. If the library already has a private repo, give its URL: the installer
clones it into an empty library folder. It then runs `tailscale funnel --bg 8766` for the relay and
`tailscale funnel --bg --https=8443 8765` for the library (443 is the relay's).

If you used the old `deploy/pi/install.sh`, the installer finds its `mcp-memory` system services and offers to
remove them, since they hold the same port. Logs: `journalctl --user -u mcp-proxy -f`,
`journalctl --user -u mcp-proxy-relay -f` and `journalctl --user -u mcp-proxy-memory-sync`.

**On the Mac**, rerun the installer with mode `proxy` so there's only one library. That sets
`memory.enabled: false` and removes the Mac's nightly sync job.

## Blocked tools

Tools that send, delete, cancel, start prints, upload, or change printer settings are blocked by default
(see `DEFAULT_DENY` in `src/mcp_proxy/config.py`). They still appear in `forward`'s description, marked
`(disabled)`. To allow one, add it to the config:

```yaml
tools:
  allow: ["mac-messages__tool_send_message"]
```

## Manual setup (development)

The [installer](#install) does all of this. To run from a clone by hand:

```bash
python3 -m venv venv && venv/bin/pip install -e ".[dev]"
```

```bash
ollama pull qwen3.5:4b
```

```bash
mkdir -p ~/.config/mcp-proxy && cp config.example.yaml ~/.config/mcp-proxy/config.yaml
```

```bash
micro ~/.config/mcp-proxy/.env
```

Put the Hack Club key (from https://ai.hackclub.com/dashboard) in that file as `HCAI_KEY=...`. A `.env` at the
project root works too (it's gitignored). The proxy loads them at startup without overriding variables that are
already set. On macOS you can use the keychain instead; the prompt keeps the key out of shell history:

```bash
security add-generic-password -U -s mcp-proxy-hackclub -a mcp-proxy -w
```

Try it:

```bash
venv/bin/python -m mcp_proxy list
```

```bash
venv/bin/python -m mcp_proxy ask "what's on my calendar tomorrow?"
```

Run a server in the foreground (it makes a bearer token on first start; `mcp-proxy token` prints it):

```bash
venv/bin/python -m mcp_proxy serve --http
```

**macOS permissions:** under launchd, `mac-messages` needs Full Disk Access. Grant it to
`venv/bin/python`'s real binary (`readlink -f venv/bin/python`) in System Settings → Privacy & Security. The
installer prints this path and offers to open the page. Spotify tools need the Spotify desktop app installed.

## Local use over stdio

```json
{ "mcpServers": { "mcp-proxy": { "command": "/path/to/mcp_proxy/venv/bin/python", "args": ["-m", "mcp_proxy", "serve", "--stdio"] } } }
```

The proxy skips any server named `mcp-proxy` during discovery, so it never connects to itself.

## Security

**Three tokens, one per hop.** A token that leaks only opens its own door.

| Token | Who holds it | Opens | Where it lives |
|---|---|---|---|
| Mac proxy | the relay only | `forward` on the Mac (tailnet only) | Mac keychain `mcp-proxy-token`; on the Pi `MCP_PROXY_UPSTREAM_TOKEN` |
| Relay | cloud agents | `forward` / `get_result` / `mac_status` / `notify_when_online` via the relay | Pi `~/.config/mcp-proxy/relay-token` (`token --relay`) |
| Webhook secret | your webhook receivers | nothing; it only proves a ping came from the relay | Pi `~/.config/mcp-proxy/webhook-secret` (`token --webhook`) |
| Memory library | cloud agents | `memory_*` on the Pi | Pi `~/.config/mcp-proxy/token` (`token`) |

The relay and the memory server refuse to start when given the Mac's token.

**Moving from one shared token** (on the Pi):

1. Rerun the installer with `library+relay`. It finds `MCP_PROXY_TOKEN` in `~/.config/mcp-proxy/.env`, moves it to
   `MCP_PROXY_UPSTREAM_TOKEN`, gives the relay and the library their own tokens, fixes file modes, and prints the
   new tokens for cloud agents (`mcp-proxy connect` shows them again).
2. Rotate the Mac's token, since it was handed to agents before: rerun the installer on the Mac and answer no to
   keeping the proxy's token. Then rerun it on the Pi, answer no to keeping the Mac's token, and paste the new one.

**Other guards:**

- **Host check.** The HTTP servers answer only to localhost and `server.allowed_hosts` (default `*.ts.net`); other
  `Host` or browser `Origin` headers get 421/403. This stops a web page from reaching the proxy through DNS rebinding.
  With `serve --no-auth` only localhost is allowed, whatever the config.
- **Limits.** 120 authenticated HTTP requests a minute in total (`server.rate_limit_per_minute`), 1 MiB bodies
  (`server.max_body_bytes`), `forward` requests up to 8,000 characters (`worker.max_request_chars`).
- **Tools a server marks destructive** (MCP `destructiveHint`) are off unless listed in `tools.allow`, even when the
  deny list misses them. `tools.deny_destructive: false` turns this off.
- **Files** the proxy creates (tokens, `relay.db`, the library, logs) are owner-only (umask 077); the installer
  also fixes `.env`, logs and the library. On Linux the services run with `NoNewPrivileges`, and sandboxed
  (read-only OS, private `/tmp`) when the kernel allows it for user services; the installer says which.
- Check dependencies for known vulnerabilities: `venv/bin/pip-audit`.

## Caveats

- **Hack Club AI rules** say the service is not for "proxies" or "coding agents". A cloud coding agent calling
  this proxy, which then calls Hack Club, may break those rules. Check with Hack Club first. To use only the
  local model, set `backends.hackclub.enabled: false`.
- With Funnel on (on the Pi), the relay and library are reachable from the public internet. Their bearer tokens are
  the only thing protecting them. To rotate one, rerun the installer and answer no to keeping that token.
- `qwen3.5:4b` is small. Requests with many steps, or servers with many tools (bambu has 75), may go wrong.
  Pass `server` to `forward` to narrow the choice, or set a bigger local model.
- Images in tool results (for example printer camera snapshots) are replaced with a placeholder.

## Logs

| | macOS | Linux |
|---|---|---|
| Proxy or library server | `~/Library/Logs/mcp-proxy/proxy.log` | `journalctl --user -u mcp-proxy -f` |
| Relay | `~/Library/Logs/mcp-proxy/relay.log` | `journalctl --user -u mcp-proxy-relay -f` |
| Nightly memory sync | `~/Library/Logs/mcp-proxy/memory-sync.log` | `journalctl --user -u mcp-proxy-memory-sync` |
| Each stdio server's stderr | `~/Library/Logs/mcp-proxy/<server>.stderr.log` | `~/.local/state/mcp-proxy/logs/<server>.stderr.log` |

## Tests

```bash
venv/bin/python -m pytest
```
