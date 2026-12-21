#!/usr/bin/env bash
# PreToolUse/PostToolUse hook for Claude's AskUserQuestion tool.
#
# PreToolUse fires before the form is drawn and carries its questions, so
# the daemon can post them to Matrix and turn a reply into key presses.
# PostToolUse fires once the form is answered (from Matrix or in the pane)
# and closes it on the daemon side. Claude no longer raises a Notification
# for this tool, and writes it to the transcript only after it is answered,
# so these hooks are the only way to see an open form.
#
# Requires: jq, curl. Never blocks the tool: always prints {} and exits 0.
set -euo pipefail
PORT="${SLACKBOT_PORT:-8787}"
agent="${SLACKBOT_AGENT:-claude}"
input="$(cat || true)"

field() { printf '%s' "$input" | jq -r "$1 // empty" 2>/dev/null || true; }

sid="$(field .session_id)"
if [ -z "$sid" ] || [ "$(field .tool_name)" != "AskUserQuestion" ]; then
  printf '{}\n'
  exit 0
fi
case "$(field .hook_event_name)" in
PreToolUse) kind=question ;;
PostToolUse) kind=question_done ;;
*)
  printf '{}\n'
  exit 0
  ;;
esac

questions="$(printf '%s' "$input" | jq -c '.tool_input.questions // []' 2>/dev/null || echo '[]')"
payload="$(jq -n \
  --arg kind "$kind" --arg sid "$sid" --arg agent "$agent" \
  --argjson questions "$questions" \
  --arg zs "${ZELLIJ_SESSION_NAME:-}" --arg zp "${ZELLIJ_PANE_ID:-}" \
  --arg tx "$(field .transcript_path)" --argjson cc_pid "$PPID" \
  '{v:1,kind:$kind,session_id:$sid,agent:$agent,questions:$questions,
    zellij_session:$zs,zellij_pane_id:$zp,transcript_path:$tx,cc_pid:$cc_pid}')"
curl -fsS --max-time 1 -H 'content-type: application/json' \
  -d "$payload" "http://127.0.0.1:${PORT}/event" >/dev/null 2>&1 || true
printf '{}\n'
exit 0
