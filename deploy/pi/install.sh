#!/usr/bin/env bash
# Set up the memory library server on a Raspberry Pi (or any systemd Linux box).
# Installs the package in a venv, copies the Pi config if there is none, and enables two systemd units:
# mcp-memory.service (the MCP server) and mcp-memory-sync.timer (nightly git snapshot).
# Sync time defaults to 03:15; override with MEMORY_SYNC_HOUR / MEMORY_SYNC_MINUTE.
set -euo pipefail
PROJECT="$(cd "$(dirname "$0")/../.." && pwd)"
RUN_AS="$(id -un)"
CONF_DIR="$HOME/.config/mcp-proxy"
ONCALENDAR="$(printf '*-*-* %02d:%02d:00' "${MEMORY_SYNC_HOUR:-3}" "${MEMORY_SYNC_MINUTE:-15}")"

[ -d "$PROJECT/venv" ] || python3 -m venv "$PROJECT/venv"
"$PROJECT/venv/bin/pip" install -q --upgrade pip
"$PROJECT/venv/bin/pip" install -q -e "$PROJECT"

mkdir -p "$CONF_DIR"
if [ ! -f "$CONF_DIR/config.yaml" ]; then
  cp "$PROJECT/deploy/pi/config.yaml" "$CONF_DIR/config.yaml"
  echo "Copied the Pi config to $CONF_DIR/config.yaml"
fi
if ! grep -qsE '^(HCAI_KEY|OPENROUTER_API_KEY)=' "$CONF_DIR/.env" "$PROJECT/.env" \
    && [ -z "${HCAI_KEY:-}" ] && [ -z "${OPENROUTER_API_KEY:-}" ]; then
  echo "WARNING: no HCAI_KEY or OPENROUTER_API_KEY found. Add one to $CONF_DIR/.env, or every post and lookup will be refused."
fi
"$PROJECT/venv/bin/python" -m mcp_proxy token > /dev/null   # create the bearer token file now
chmod 600 "$CONF_DIR/.env" 2>/dev/null || true
chmod 700 "$CONF_DIR"
[ -d "$HOME/memory-library" ] && chmod 700 "$HOME/memory-library"

for unit in mcp-memory.service mcp-memory-sync.service mcp-memory-sync.timer; do
  sed -e "s#__PROJECT__#$PROJECT#g" -e "s#__USER__#$RUN_AS#g" -e "s#__ONCALENDAR__#$ONCALENDAR#g" \
      -e "s#__HOME__#$HOME#g" \
      "$PROJECT/deploy/pi/$unit" | sudo tee "/etc/systemd/system/$unit" > /dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable --now mcp-memory.service mcp-memory-sync.timer
sudo systemctl restart mcp-memory.service

echo "Memory server: http://127.0.0.1:8765/mcp (logs: journalctl -u mcp-memory -f)"
echo "Nightly sync:  $ONCALENDAR (logs: journalctl -u mcp-memory-sync)"
echo "Bearer token:  $PROJECT/venv/bin/python -m mcp_proxy token"
