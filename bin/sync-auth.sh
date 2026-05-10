#!/usr/bin/env bash
# Copy host Claude Pro + Codex Pro OAuth credentials into the bot HOME used by
# the reviewer container. Run this once after first install, and again every
# time you re-login on the host (`claude /login` / `codex login`).
#
# Why a separate bot HOME?
# Mounting ~/.claude or ~/.codex directly would let the bot pollute your
# personal CLI history with hundreds of bot-driven sessions per day. The
# bot HOME at ./data/bot-home isolates the bot's session/history/cache from
# yours; only the credential files are seeded from the host.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BOT_HOME="${REPO_ROOT}/data/bot-home"

# Defaults match docker-compose.yaml. Override via env.
REVIEWER_UID="${REVIEWER_UID:-$(id -u)}"
REVIEWER_GID="${REVIEWER_GID:-$(id -g)}"

require_file() {
  local path="$1"
  local hint="$2"
  if [[ ! -f "$path" ]]; then
    echo "ERROR: $path not found." >&2
    echo "Hint: $hint" >&2
    exit 1
  fi
}

require_file "$HOME/.claude/.credentials.json" \
  "run 'claude /login' on host first, then re-run this script."
require_file "$HOME/.codex/auth.json" \
  "run 'codex login' on host first, then re-run this script."

mkdir -p "${BOT_HOME}/.claude" "${BOT_HOME}/.codex"

# Always re-copy credential files (they may have been refreshed on host).
cp -p "$HOME/.claude/.credentials.json" "${BOT_HOME}/.claude/.credentials.json"
cp -p "$HOME/.codex/auth.json"          "${BOT_HOME}/.codex/auth.json"

# NOTE: we deliberately do NOT copy ~/.claude/settings.json or ~/.codex/config.toml.
# Those files often reference host-only paths (hooks, MCP servers, scripts)
# which break the headless CLI inside the container with errors like:
#   "SessionEnd hook [python3 ~/.claude/hooks/X.py] failed: No such file"
# and result in empty stdout from `claude --print`. The bot only needs the
# OAuth credential files; everything else stays at CLI defaults.
rm -f "${BOT_HOME}/.claude/settings.json" "${BOT_HOME}/.codex/config.toml"

# Ownership + permissions: must match the container's reviewer user. Use sudo
# only if we are not already running as that UID — chown of equal-uid files is
# a no-op so we skip it for the common single-user case.
if [[ "$(id -u)" -ne "${REVIEWER_UID}" || "$(id -g)" -ne "${REVIEWER_GID}" ]]; then
  echo "chown ${BOT_HOME} → ${REVIEWER_UID}:${REVIEWER_GID} (requires sudo)"
  sudo chown -R "${REVIEWER_UID}:${REVIEWER_GID}" "${BOT_HOME}"
fi

chmod 700 "${BOT_HOME}/.claude" "${BOT_HOME}/.codex"
chmod 600 "${BOT_HOME}/.claude/.credentials.json" "${BOT_HOME}/.codex/auth.json"

echo "✓ Synced auth into ${BOT_HOME}"
echo "  - .claude/.credentials.json (mode 600)"
echo "  - .codex/auth.json          (mode 600)"
echo
echo "Verify with:"
echo "  docker compose run --rm reviewer claude -p 'say only OK'"
echo "  docker compose run --rm reviewer codex exec 'say only OK'"
