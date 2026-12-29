#!/usr/bin/env bash
# Bridge hook for the Antigravity CLI (agy). One script serves both events
# installed in ~/.gemini/config/hooks.json:
#   SessionStart  -> "start" event, so the daemon tails the transcript
#   PreInvocation -> "prompt" or "name" event, on the first model call only
# Antigravity sends camelCase JSON on stdin and parses stdout strictly, so
# every path prints exactly one JSON object. Requires: jq, curl.
set -euo pipefail
PORT="${SLACKBOT_PORT:-8787}"
agent="antigravity"
input="$(cat || true)"

field() {
  printf '%s' "$input" | jq -r "$1 // empty" 2>/dev/null || true
}

post() {
  curl -fsS --max-time 1 -H 'content-type: application/json' \
    -d "$1" "http://127.0.0.1:${PORT}/event" >/dev/null 2>&1
}

# Antigravity runs hooks as `sh -c <command>`, so the agy process is the
# parent of our parent shell. The daemon probes this pid to see the session end.
agent_pid() {
  local pid="$PPID"
  case "$(cat "/proc/$pid/comm" 2>/dev/null || true)" in
  sh | dash | bash) pid="$(awk '{print $4}' "/proc/$pid/stat" 2>/dev/null || echo "$pid")" ;;
  esac
  printf '%s' "$pid"
}

sid="$(field '.conversationId')"
root="$(field '.rootConversationId')"
# Subagents get their own conversation id under the same root; mirroring them
# would open a Matrix thread per subagent.
if [ -z "$sid" ] || { [ -n "$root" ] && [ "$root" != "$sid" ]; }; then
  printf '{}\n'
  exit 0
fi

event_name="$(field '.hookEventName')"
cwd="$(field '.cwd')"
[ -n "$cwd" ] || cwd="$PWD"
transcript_path="$(field '.transcriptPath')"
cc_pid="$(agent_pid)"

event_json() {
  jq -n \
    --arg kind "$1" --arg sid "$sid" --arg agent "$agent" --arg cwd "$cwd" \
    --arg zs "${ZELLIJ_SESSION_NAME:-}" --arg zp "${ZELLIJ_PANE_ID:-}" \
    --arg tx "$transcript_path" --argjson cc_pid "$cc_pid" \
    '{v:1,kind:$kind,session_id:$sid,agent:$agent,cwd:$cwd,zellij_session:$zs,
      zellij_pane_id:$zp,transcript_path:$tx,cc_pid:$cc_pid}'
}

case "$event_name" in
SessionStart)
  post "$(event_json start | jq '. + {resumed:false}')" || true
  ;;
PreInvocation)
  # PreInvocation fires before every model call; only the first one in a turn
  # carries a new user prompt.
  invocation="$(field '.invocationNum')"
  if [ -n "$invocation" ] && [ "$invocation" != "0" ]; then
    printf '{}\n'
    exit 0
  fi
  prompt="$(field '.lastUserInput')"
  name="$(printf '%s' "$prompt" |
    sed -n -E \
      -e 's@^rn[[:space:]]+([^[:space:]]+)[[:space:]]*$@\1@p' \
      -e 's@^[/#!$](rn|rename|register)[[:space:]]+([^[:space:]]+)[[:space:]]*$@\2@p')"
  if [ -n "$name" ]; then
    if post "$(event_json name | jq --arg n "$name" '. + {name:$n}')"; then
      reason="Renamed Matrix thread to $name"
    else
      reason="Matrix bridge unavailable; rename command not sent to $agent"
    fi
    # Stop the turn so the rename command never reaches the model.
    jq -n --arg r "$reason" \
      '{injectSteps:[{errorMessage:{userMessage:$r}}],terminationBehavior:"terminate"}'
    exit 0
  fi
  post "$(event_json prompt | jq --arg t "$prompt" '. + {text:$t}')" || true
  ;;
esac
printf '{}\n'
exit 0
