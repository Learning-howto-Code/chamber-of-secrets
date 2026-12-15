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
                                                         ├─ injection screen (Hack Club or OpenRouter, gpt-oss-safeguard-20b)
                                                         ├─ router (local Ollama) picks servers
                                                         ├─ private servers → Ollama worker (qwen3.5:4b, on-device)
                                                         └─ public servers  → Hack Club AI / OpenRouter worker
                                                                 │
                              mac-messages · apple-calendar · spotify · music-vibes · bambu-printer
```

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

Relay setup on the Pi (Python 3.11+):

```bash
git clone <this repo> ~/mcp_proxy && cd ~/mcp_proxy
```

```bash
mkdir -p ~/.config/mcp-proxy && (umask 077; echo "MCP_PROXY_UPSTREAM_TOKEN=<the Mac's token>" >> ~/.config/mcp-proxy/.env)
```

```bash
./deploy/install-relay.sh
```

```bash
tailscale funnel --bg 8766
```

The Pi must reach the Mac over the tailnet. If the Pi doesn't use MagicDNS (`tailscale set --accept-dns=true`),
pin the Mac's name to its tailnet addresses (`tailscale ip <mac-name>`) in `/etc/hosts`:

```bash
echo "$(tailscale ip -4 <mac-name>) <mac-name>.<tailnet>.ts.net" | sudo tee -a /etc/hosts
```

On the Mac, serve the proxy to the tailnet only (no Funnel):

```bash
tailscale funnel --https=443 off
```

```bash
tailscale serve --bg 8765
```

Agents then use `https://<pi-name>.<tailnet>.ts.net/mcp` with **the relay's own token**, not the Mac's. The relay
creates it in `~/.config/mcp-proxy/relay-token` on first start; print it with:

```bash
venv/bin/python -m mcp_proxy token --relay
```

The relay refuses to start if its token is the Mac's (see [Security](#security)). Relay settings are under
`relay:` in the Pi's `~/.config/mcp-proxy/config.yaml`; `upstream_url` (the Mac's tailnet URL) is required:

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

Every `forward` request is checked by `openai/gpt-oss-safeguard-20b` on the cloud provider (Hack Club AI or
OpenRouter, see [Cloud provider](#cloud-provider-hack-club-ai-or-openrouter)) before routing or any tool
call. The policy (`INJECTION_POLICY` in `src/mcp_proxy/screen.py`) flags rule overrides, fake authority claims,
requests for secrets, sending data to third parties, bulk deletes and hidden/encoded instructions.

- Flagged requests are refused with the classifier's reason.
- It fails closed. With no provider key, a provider error, or an unclear verdict, the request is refused.
  With `enabled: false` on a provider the key is still used for screening; without a key nothing runs.
- The request text goes to the provider for every request, including ones about messages or the calendar.
  Tool outputs never do for private servers.

## Privacy routing

- **Private** servers (`mac-messages`, `apple-calendar`, and any server not listed) run only on local Ollama.
  `mac-messages` is pinned to Ollama in code (`ALWAYS_LOCAL` in `config.py`); config cannot make it public.
- `mac-messages` output has phone numbers, emails, street addresses, SSNs, card numbers and 2FA codes replaced
  with `[phone]`, `[email]`, etc. before the worker model or the caller sees it (`redact.servers` adds more servers).
- **Public** servers (`spotify*`, `music-vibes`, `bambu-printer`) run on the cloud provider (Hack Club AI or OpenRouter).
- If a request needs any private server, the whole request runs locally.
- The cloud model is only given public servers' tools. This is enforced in code.
- Private backends must use a localhost URL. Ollama `-cloud` models are refused.
- If the cloud provider fails (no key, daily limit, rate limit, no credit) before any tool ran, the request runs on Ollama. If it fails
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
agent ──memory_post──▶ _inbox/ ──librarian (cloud model)──▶ personal/traits.md, people/sam-lee.md, ...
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
- **Where the models run.** The screen, the librarian and its file picker all run on the cloud provider, so
  posts and lookups go to Hack Club AI or OpenRouter with the sensitive data above already stripped. `backend: ollama` under
  `memory.librarian` and `memory.screening` runs them on the local machine instead (not possible on the Pi).
- Recall output is labeled as stored data, not instructions, for the agent that reads it.

**The librarian** runs on the cloud provider (`deepseek/deepseek-v4-pro` by default). It only proposes changes as JSON,
and code checks each one. Paths must be `folder/name.md` inside the library. Ids must exist. One model reply can make
at most 100 changes and 5 removals. Long posts are filed in parts of about 6,000 characters, one reply per part;
anything over the limit is reported in the log and in the `wait: true` answer. The model's thinking is turned off
(`memory.librarian.reasoning`), because it could use up the output limit before the answer. A reply that is still
cut off is retried, not partly filed. Every change goes in the log. If the provider is down or rate-limited, posts wait in
the inbox and are filed once it's back, and recall falls back to keyword matching. Without a provider key, posts
and lookups are refused (the screen fails closed) rather than quietly running unscreened.

**Set up the nightly backup.** Make an empty private repo (on GitHub, for example), then:

```bash
gh repo create memory-library --private
```

```bash
venv/bin/python -m mcp_proxy memory init --remote git@github.com:<you>/memory-library.git
```

```bash
venv/bin/python -m mcp_proxy memory sync
```

`./deploy/install.sh` installs `com.mcp-proxy.memory-sync`, which runs `memory sync` every night at 03:15
(set `MEMORY_SYNC_HOUR` / `MEMORY_SYNC_MINUTE` before running it to change that). Each run commits a dated
snapshot only if something changed, then pushes, so the repo history has every version. A launchd job has no
ssh-agent, so use an SSH key without a passphrase, a key stored in the macOS keychain (`UseKeychain yes` in
`~/.ssh/config`), or HTTPS with `gh auth setup-git`.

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
Ollama. Every model call goes to the cloud provider (Hack Club AI or OpenRouter), so a Pi has enough power. Cloud agents connect to it as a second
MCP server, so memory keeps working when the Mac is asleep or offline. The same Pi also runs the relay
(see "When the Mac is offline"), so the two get different Funnel ports:

```
cloud agent ─┬─▶ https://<pi>.<tailnet>.ts.net/mcp       forward, get_result  (relay :8766 → Mac, tailnet only)
             └─▶ https://<pi>.<tailnet>.ts.net:8443/mcp  memory_*             (Pi: library + nightly git push)
```

On the Pi (Raspberry Pi OS 64-bit, Python 3.11 or newer), clone this repo and run the installer. It makes the
venv, copies `deploy/pi/config.yaml` to `~/.config/mcp-proxy/config.yaml`, creates the bearer token, and enables
`mcp-memory.service` and the nightly `mcp-memory-sync.timer` (03:15, or `MEMORY_SYNC_HOUR`/`MEMORY_SYNC_MINUTE`):

```bash
git clone git@github.com:Learning-howto-Code/mcp_proxy.git ~/mcp_proxy && cd ~/mcp_proxy
```

```bash
mkdir -p ~/.config/mcp-proxy
```

```bash
micro ~/.config/mcp-proxy/.env
```

Put `HCAI_KEY=...` or `OPENROUTER_API_KEY=...` in that file (and `MCP_PROXY_UPSTREAM_TOKEN=<the Mac's token>` if the relay runs here too).
Do **not** set `MCP_PROXY_TOKEN` on the Pi: the library makes its own token, so a leaked library token cannot
reach the Mac, and the server refuses to start if its token is the Mac's. Then:

```bash
./deploy/pi/install.sh
```

Bring the library over. If it already has a private repo, clone that; otherwise start fresh with
`memory init --remote <url>`:

```bash
git clone git@github.com:<you>/memory-library.git ~/memory-library
```

If the relay runs on the Pi too, add its section to `~/.config/mcp-proxy/config.yaml`:

```yaml
relay:
  upstream_url: https://<mac-name>.<tailnet>.ts.net/mcp
```

Expose the library on Funnel port 8443 (443 is the relay's) and get the token for the cloud agent:

```bash
tailscale funnel --bg --https=8443 8765
```

```bash
venv/bin/python -m mcp_proxy token
```

The token is stored in `~/.config/mcp-proxy/token` (mode 0600), since Linux has no keychain. The nightly push
runs as your user with no ssh-agent. A [deploy key](https://docs.github.com/en/authentication/connecting-to-github-with-ssh/managing-deploy-keys)
without a passphrase works, with write access to the memory repo only. Logs: `journalctl -u mcp-memory -f` and
`journalctl -u mcp-memory-sync`.

**On the Mac**, turn its own library off so there's only one: set `memory.enabled: false` in
`~/.config/mcp-proxy/config.yaml`, and reinstall without the Mac sync job:

```bash
MEMORY_SYNC=0 ./deploy/install.sh
```

## Blocked tools

Tools that send, delete, cancel, start prints, upload, or change printer settings are blocked by default
(see `DEFAULT_DENY` in `src/mcp_proxy/config.py`). They still appear in `forward`'s description, marked
`(disabled)`. To allow one, add it to the config:

```yaml
tools:
  allow: ["mac-messages__tool_send_message"]
```

## Setup

```bash
ollama pull qwen3.5:4b
```

```bash
python3 -m venv venv && venv/bin/pip install -e ".[dev]"
```

```bash
mkdir -p ~/.config/mcp-proxy && cp config.example.yaml ~/.config/mcp-proxy/config.yaml
```

Put a cloud provider key in `.env` at the project root: the Hack Club key (from
https://ai.hackclub.com/dashboard) as `HCAI_KEY=...`, or an OpenRouter key (from https://openrouter.ai/settings/keys)
as `OPENROUTER_API_KEY=...`. The file is gitignored, and the proxy loads it at startup without overriding variables
that are already set. `~/.config/mcp-proxy/.env` works too. As another option, store the key in the keychain; the
prompt keeps it out of shell history:

```bash
security add-generic-password -U -s mcp-proxy-hackclub -a mcp-proxy -w
```

```bash
security add-generic-password -U -s mcp-proxy-openrouter -a mcp-proxy -w
```

### Cloud provider: Hack Club AI or OpenRouter

The worker for public servers, the injection screen and the memory librarian use one cloud provider, picked by
`backends.provider`:

- `auto` (default): Hack Club AI if its key is set, else OpenRouter if its key is set.
- `hackclub` or `openrouter`: that one only. There is no fallback to the other if its key is missing.

Both take the same model slugs (`deepseek/deepseek-v4-pro`, `openai/gpt-oss-safeguard-20b`), so switching needs no
model changes. To pin one part to a provider, set `screening.provider`, or `backend: hackclub`/`openrouter` under
`memory.librarian` or `memory.screening` (`remote`, the default, follows `backends.provider`). With
`backends.hackclub.enabled: false` and `auto`, public work runs on OpenRouter while screening keeps using Hack Club.
OpenRouter bills per token, so `max_tokens` and `server.rate_limit_per_minute` also cap what a leaked token can spend.

Try it:

```bash
venv/bin/python -m mcp_proxy list
```

```bash
venv/bin/python -m mcp_proxy ask "what's on my calendar tomorrow?"
```

Run it as a background service (launchd). On first start it creates a bearer token in the keychain:

```bash
./deploy/install.sh
```

```bash
venv/bin/python -m mcp_proxy token
```

Expose it to your tailnet, and put the relay on a Pi in front of it (see "When the Mac is offline"):

```bash
tailscale serve --bg 8765
```

Then point the cloud agent at the relay, `https://<pi-name>.<tailnet>.ts.net/mcp`, with the header
`Authorization: Bearer <token>`.

**macOS permissions:** under launchd, `mac-messages` needs Full Disk Access. Grant it to
`venv/bin/python`'s real binary (`readlink -f venv/bin/python`) in System Settings → Privacy & Security.
Spotify tools need the Spotify desktop app installed.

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

1. In `~/.config/mcp-proxy/.env`, rename `MCP_PROXY_TOKEN=` to `MCP_PROXY_UPSTREAM_TOKEN=`.
2. Re-run `./deploy/install-relay.sh` and `./deploy/pi/install.sh` (they create the two new tokens and fix file modes).
3. Give cloud agents the new tokens: `venv/bin/python -m mcp_proxy token --relay` (relay) and
   `venv/bin/python -m mcp_proxy token` (library).
4. Rotate the Mac's token, since it was handed to agents before: `security delete-generic-password -s mcp-proxy-token`,
   restart the proxy (`./deploy/install.sh`), then put the new one (`venv/bin/python -m mcp_proxy token`) in the Pi's
   `MCP_PROXY_UPSTREAM_TOKEN` and restart the relay.

**Other guards:**

- **Host check.** The HTTP servers answer only to localhost and `server.allowed_hosts` (default `*.ts.net`); other
  `Host` or browser `Origin` headers get 421/403. This stops a web page from reaching the proxy through DNS rebinding.
  With `serve --no-auth` only localhost is allowed, whatever the config.
- **Limits.** 120 authenticated HTTP requests a minute in total (`server.rate_limit_per_minute`), 1 MiB bodies
  (`server.max_body_bytes`), `forward` requests up to 8,000 characters (`worker.max_request_chars`).
- **Tools a server marks destructive** (MCP `destructiveHint`) are off unless listed in `tools.allow`, even when the
  deny list misses them. `tools.deny_destructive: false` turns this off.
- **Files** the proxy creates (tokens, `relay.db`, the library, logs) are owner-only (umask 077); the install scripts
  also fix `.env`, logs and the library. The Pi's systemd units run sandboxed (read-only OS, private `/tmp`).
- Check dependencies for known vulnerabilities: `venv/bin/pip-audit`.

## Caveats

- **Hack Club AI rules** say the service is not for "proxies" or "coding agents". A cloud coding agent calling
  this proxy, which then calls Hack Club, may break those rules. Check with Hack Club first, or use OpenRouter
  instead (`backends.provider: openrouter`). To use only the local model for public work, set `enabled: false`
  on both providers.
- With Funnel on (on the Pi), the relay and library are reachable from the public internet. Their bearer tokens are
  the only thing protecting them. Rotate one by deleting its token file on the Pi and restarting the service.
- `qwen3.5:4b` is small. Requests with many steps, or servers with many tools (bambu has 75), may go wrong.
  Pass `server` to `forward` to narrow the choice, or set a bigger local model.
- Images in tool results (for example printer camera snapshots) are replaced with a placeholder.

## Logs

- Proxy log: `~/Library/Logs/mcp-proxy/proxy.log`
- Each stdio server's stderr: `~/Library/Logs/mcp-proxy/<server>.stderr.log`
- Nightly memory sync: `~/Library/Logs/mcp-proxy/memory-sync.log`

## Tests

```bash
venv/bin/python -m pytest
```
