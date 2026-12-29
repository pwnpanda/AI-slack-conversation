#!/usr/bin/env bash
# Install the claude-slack-bot bridge extension for the pi coding agent.
# pi auto-discovers ~/.pi/agent/extensions/*.ts; running pi sessions pick it
# up after /reload or a restart.
set -euo pipefail

SOURCE_DIR="$(cd "$(dirname "$0")" && pwd)"
TARGET_DIR="${HOME}/.pi/agent/extensions"

mkdir -p "${TARGET_DIR}"
install -m 0644 "${SOURCE_DIR}/pi/claude-slack-bot.ts" "${TARGET_DIR}/claude-slack-bot.ts"
echo "Installed pi extension into ${TARGET_DIR}/claude-slack-bot.ts"
