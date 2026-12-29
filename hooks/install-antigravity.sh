#!/usr/bin/env bash
set -euo pipefail

SOURCE_DIR="$(cd "$(dirname "$0")" && pwd)"

python3 "${SOURCE_DIR}/install_agent_hooks.py" \
  --agent antigravity \
  --format antigravity \
  --settings "${HOME}/.gemini/config/hooks.json" \
  --hooks-dir "${HOME}/.gemini/hooks/claude-slack-bot" \
  SessionStart:antigravity.sh \
  PreInvocation:antigravity.sh
