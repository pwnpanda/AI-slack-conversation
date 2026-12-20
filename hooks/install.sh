#!/usr/bin/env bash
set -euo pipefail

SOURCE_DIR="$(cd "$(dirname "$0")" && pwd)"

python3 "${SOURCE_DIR}/install_agent_hooks.py" \
  --agent claude \
  --settings "${HOME}/.claude/settings.json" \
  --hooks-dir "${HOME}/.claude/hooks/claude-slack-bot" \
  SessionStart:session_start.sh \
  UserPromptSubmit:prompt.sh \
  Stop:stop.sh \
  Notification:notify.sh \
  PreToolUse@AskUserQuestion:question.sh \
  PostToolUse@AskUserQuestion:question.sh \
  SessionEnd:session_end.sh
