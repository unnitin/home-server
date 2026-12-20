#!/usr/bin/env bash
set -euo pipefail

# Do not run via sudo; brew refuses root installs
if [[ ${EUID:-0} -eq 0 ]]; then
  echo "❌ Do not run this with sudo. Run as your user."
  exit 2
fi

# Ensure Homebrew exists
if ! command -v brew >/dev/null 2>&1; then
  echo "❌ Homebrew not found. Install from https://brew.sh and re-run."
  exit 1
fi

echo "=== Installing Colima + Docker CLI (via Homebrew) ==="

need_formula() { brew list --formula "$1" >/dev/null 2>&1 || brew install "$1"; }

need_formula colima
need_formula docker              # Docker CLI (includes Compose v2 in recent builds)
brew list --formula docker-compose >/dev/null 2>&1 || brew install docker-compose || true
need_formula jq

# Compose is a Docker CLI plugin, and Homebrew's isn't where the CLI looks:
# without this, `docker compose` is an unknown command and Immich can't deploy.
plugins="$(brew --prefix)/lib/docker/cli-plugins"
cfg="$HOME/.docker/config.json"
mkdir -p "$HOME/.docker"
[[ -s "$cfg" ]] || echo '{}' >"$cfg"
if ! jq -e --arg d "$plugins" '(.cliPluginsExtraDirs // []) | index($d)' "$cfg" >/dev/null; then
  tmp="$(mktemp)"
  jq --arg d "$plugins" '.cliPluginsExtraDirs = ((.cliPluginsExtraDirs // []) + [$d])' \
    "$cfg" >"$tmp" && mv "$tmp" "$cfg"
  echo "Added $plugins to $cfg (cliPluginsExtraDirs)"
fi
if docker compose version >/dev/null 2>&1; then
  echo "docker compose: $(docker compose version --short 2>/dev/null)"
else
  echo "❌ docker compose still isn't found; see docs/INSTALL.md (Docker)."
  exit 1
fi

echo "Colima and Docker installed."
