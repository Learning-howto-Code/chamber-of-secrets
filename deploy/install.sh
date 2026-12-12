#!/usr/bin/env bash
# Install (or reinstall) the proxy and the nightly memory sync as launchd user agents.
# Sync time defaults to 03:15; override with MEMORY_SYNC_HOUR / MEMORY_SYNC_MINUTE.
# If the library lives on the Pi instead (deploy/pi/install.sh), run with MEMORY_SYNC=0 to skip the sync job.
set -euo pipefail
PROJECT="$(cd "$(dirname "$0")/.." && pwd)"
AGENTS="$HOME/Library/LaunchAgents"
HOUR="${MEMORY_SYNC_HOUR:-3}"
MINUTE="${MEMORY_SYNC_MINUTE:-15}"
mkdir -p "$HOME/Library/Logs/mcp-proxy" "$AGENTS"

# Owner-only: keys in .env, logs that quote requests, and the memory library.
chmod 700 "$HOME/Library/Logs/mcp-proxy"
find "$HOME/Library/Logs/mcp-proxy" -type f -exec chmod 600 {} +
for f in "$PROJECT/.env" "$HOME/.config/mcp-proxy/.env"; do [ -f "$f" ] && chmod 600 "$f"; done
[ -d "$HOME/.config/mcp-proxy" ] && chmod 700 "$HOME/.config/mcp-proxy"
[ -d "$HOME/memory-library" ] && chmod 700 "$HOME/memory-library"

NAMES=(com.mcp-proxy)
if [ "${MEMORY_SYNC:-1}" != "0" ]; then
  NAMES+=(com.mcp-proxy.memory-sync)
else
  launchctl bootout "gui/$(id -u)" "$AGENTS/com.mcp-proxy.memory-sync.plist" 2>/dev/null || true
  rm -f "$AGENTS/com.mcp-proxy.memory-sync.plist"
fi

for name in "${NAMES[@]}"; do
  target="$AGENTS/$name.plist"
  sed -e "s#__PROJECT__#$PROJECT#g" -e "s#__HOME__#$HOME#g" \
      -e "s#__HOUR__#$HOUR#g" -e "s#__MINUTE__#$MINUTE#g" \
      "$PROJECT/deploy/$name.plist" > "$target"
  launchctl bootout "gui/$(id -u)" "$target" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$target"
  echo "Loaded $target"
done
if [ "${MEMORY_SYNC:-1}" != "0" ]; then
  printf 'Memory sync runs daily at %02d:%02d. Logs in ~/Library/Logs/mcp-proxy/\n' "$HOUR" "$MINUTE"
fi
