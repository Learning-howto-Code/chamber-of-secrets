#!/usr/bin/env bash
# Install mcp_proxy on macOS or Linux.
#
#   curl -fsSL https://raw.githubusercontent.com/Learning-howto-Code/mcp_proxy/main/install.sh | bash
#   curl -fsSL .../install.sh | bash -s -- --mode library      (flags go after `-s --`)
#   ./install.sh [--mode both|proxy|library|relay|library+relay] [--yes] [--no-tailscale] [--uninstall]
#
# This script only gets the code and the Python environment ready: it checks for git and Python 3.11+, clones
# the repo (or updates it), builds the venv, and then hands over to `mcp-proxy install`, which asks the
# questions, saves keys, writes the config and installs the background services.
#
# MCP_PROXY_DIR  where to clone when run through curl (default ~/mcp_proxy)
# MCP_PROXY_REPO / MCP_PROXY_BRANCH  clone another fork or branch
set -euo pipefail

REPO_URL="${MCP_PROXY_REPO:-https://github.com/Learning-howto-Code/mcp_proxy.git}"
BRANCH="${MCP_PROXY_BRANCH:-main}"

say() { printf '%s\n' "$*"; }
die() { printf '\nerror: %s\n' "$*" >&2; exit 1; }

case "$(uname -s)" in
  Darwin) OS=mac ;;
  Linux) OS=linux ;;
  *) die "mcp_proxy installs on macOS and Linux only." ;;
esac

# ---- the code: this script's own clone, or clone/update one
SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi
if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/pyproject.toml" ] && [ -d "$SCRIPT_DIR/src/mcp_proxy" ]; then
  PROJECT="$SCRIPT_DIR"
else
  if ! git --version >/dev/null 2>&1; then
    if [ "$OS" = mac ]; then
      die "git is needed. Run: xcode-select --install   (then run this installer again)"
    fi
    die "git is needed. Run: sudo apt install git   (or your distro's package manager)"
  fi
  PROJECT="${MCP_PROXY_DIR:-$HOME/mcp_proxy}"
  if [ -d "$PROJECT/.git" ]; then
    say "Updating $PROJECT"
    git -C "$PROJECT" pull --ff-only --quiet || say "Could not update it (local changes?); using the code as it is."
  elif [ -e "$PROJECT" ] && [ -n "$(ls -A "$PROJECT" 2>/dev/null)" ]; then
    die "$PROJECT already exists and isn't a clone of mcp_proxy. Set MCP_PROXY_DIR to another folder."
  else
    say "Downloading mcp_proxy to $PROJECT"
    git clone --quiet --branch "$BRANCH" "$REPO_URL" "$PROJECT"
  fi
fi
cd "$PROJECT"

# ---- Python 3.11 or newer
version_ok() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1; }
PY=""
for candidate in python3.14 python3.13 python3.12 python3.11 python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  if command -v "$candidate" >/dev/null 2>&1 && version_ok "$candidate"; then
    PY="$(command -v "$candidate")"
    break
  fi
done
if [ -z "$PY" ]; then
  if [ "$OS" = mac ]; then
    die "Python 3.11 or newer is needed. Install it with Homebrew (https://brew.sh): brew install python@3.12"
  fi
  die "Python 3.11 or newer is needed. On Debian, Ubuntu or Raspberry Pi OS: sudo apt install python3 python3-venv"
fi

# ---- virtualenv and packages
if [ -x venv/bin/python ] && ! version_ok venv/bin/python; then
  say "The existing venv uses an old Python; rebuilding it."
  rm -rf venv
fi
if [ ! -x venv/bin/python ]; then
  say "Creating the Python environment with $("$PY" --version 2>&1)"
  if ! "$PY" -m venv venv; then
    rm -rf venv
    die "Could not create a virtualenv. On Debian, Ubuntu or Raspberry Pi OS: sudo apt install python3-venv"
  fi
fi
case " $* " in
  *" --uninstall "*) uninstalling=1 ;;
  *) uninstalling=0 ;;
esac
if [ "$uninstalling" = 0 ] || ! venv/bin/python -c 'import mcp_proxy.installer' >/dev/null 2>&1; then
  say "Installing Python packages (the first run takes a minute)"
  venv/bin/python -m pip install --quiet --disable-pip-version-check --upgrade pip
  venv/bin/python -m pip install --quiet --disable-pip-version-check -e .
fi

# ---- hand over to the setup wizard. Piped from curl, stdin is this script, so questions read the terminal.
if [ -t 0 ]; then
  exec venv/bin/python -m mcp_proxy install "$@"
elif (exec </dev/tty) 2>/dev/null; then
  exec venv/bin/python -m mcp_proxy install "$@" </dev/tty
else
  exec venv/bin/python -m mcp_proxy install "$@"
fi
