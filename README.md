# claude-slack-bot

Bridge between Claude Code, Codex, Gemini CLI, Antigravity CLI (`agy`), and pi coding agent sessions and Matrix: mirrors selected agent sessions into Matrix threads, and types your Matrix replies back into the originating Zellij pane.

> **Branches:** develop on `main` and push to it directly; the daemon runs from `main`.
> It carries the dedicated-`ai`-zellij-session behaviour (`/new` and `/resume` spawn agent
> panes into the `ai` session, never the human's `main`) plus the `zellij-ai` systemd
> bootstrap. `ai-zellij-session`, the former development branch, was merged into `main` on
> 2026-12-21 and is no longer developed.

> Migrated from Slack to Matrix on the `matrix-port` branch. The repo name (`claude-slack-bot`) and Python package (`slackbot`) are unchanged from the Slack era; the transport underneath them is now Matrix.

## What this does

Registers Claude sessions with `/rn <name>`, and auto-registers Codex, Gemini, Antigravity, and pi sessions because those CLIs do not provide the same custom slash-command path. The bot posts a top-level message naming the session and mirrors every subsequent prompt, response, and notification into the thread beneath it. Replying in that Matrix thread types your reply into the originating Zellij pane (via `zellij action write-chars`).

## Use cases

- Mobile notifications when CC asks for input or finishes a long-running turn
- Reply to CC from your phone — text is typed into the live terminal session
- Monitor multiple parallel CC sessions from one Matrix room
- Long-lived searchable archive of selected bug-bounty sessions

## Requirements

- Linux or WSL2 (with systemd enabled in `/etc/wsl.conf`)
- Python 3.13, `uv`
- Zellij ≥ 0.44
- `jq`, `curl` (for hook scripts)
- A self-hosted Matrix homeserver (Continuwuity recommended; Synapse works too) reachable from the daemon host
- A Matrix bot account with an access token
- Claude Code CLI, Codex CLI, Gemini CLI, Antigravity CLI (`agy`), or the pi coding agent
  (`@earendil-works/pi-coding-agent`, installed under nvm Node)
- Optional local chat: llama.cpp `llama-server` with tools on the Windows host, see `H:\llm\README.md`;
  requires `MATRIX_USER_USER_ID` (see Usage)

## Installation / Setup

### 1. Provision the Matrix bot account + rooms

Server-side provisioning lives in `homelabs/Matrix/provision-users.sh` — run that on the Continuwuity LXC to create the `@ai-bot:chat.robinlunde.com` user, the human user, and the three per-agent rooms (`#claude`, `#codex`, `#gemini`). The script prints the bot's access token at the end; copy it into the env file in step 2.

If you are setting this up against a different homeserver, the steps are:

1. Register the bot user via your server's admin API (`POST /_synapse/admin/v2/users/...` for Synapse, equivalent admin command room on Continuwuity).
2. Log in once as the bot via `POST /_matrix/client/v3/login` with `type=m.login.password` and persist the returned `access_token` + `device_id`.
3. Create one room per agent (`#claude`, `#codex`, `#gemini`), invite the bot and your user, accept invites.
4. Record each room's internal ID (`!abc:server`) — that is what the daemon needs, not the human-readable alias.

### 2. Create the env file

```bash
mkdir -p ~/.config/claude-slack-bot
cat > ~/.config/claude-slack-bot/env <<'EOF'
MATRIX_HOMESERVER=https://chat.robinlunde.com
MATRIX_USER_ID=@ai-bot:chat.robinlunde.com
MATRIX_ACCESS_TOKEN=syt_...
MATRIX_DEVICE_ID=slackbot-daemon
# Fallback room used when an agent has no per-agent room set.
MATRIX_ROOM_ID=!default:chat.robinlunde.com
# Per-agent rooms.
MATRIX_ROOM_ID_CLAUDE=!claude:chat.robinlunde.com
MATRIX_ROOM_ID_CODEX=!codex:chat.robinlunde.com
MATRIX_ROOM_ID_GEMINI=!gemini:chat.robinlunde.com
MATRIX_ROOM_ID_ANTIGRAVITY=!antigravity:chat.robinlunde.com
SLACKBOT_PORT=8787
LOG_LEVEL=INFO
# Optional: override the Codex executable resolved inside the `ai` Zellij session.
# SLACKBOT_NEW_CODEX_PANE_COMMAND=/path/to/codex
# Optional: override the Antigravity executable for /newAgy (default: agy).
# SLACKBOT_NEW_AGY_PANE_COMMAND=/path/to/agy
# pi runs sandboxed through pi-box (~/git/priv/pi-box), whose launcher finds Node itself:
SLACKBOT_NEW_PI_PANE_COMMAND="$HOME/.local/bin/pi"
# Without pi-box, pi is a Node CLI under nvm, which the service PATH lacks; bin/nvm-run finds it:
# SLACKBOT_NEW_PI_PANE_COMMAND="$HOME/.local/share/claude-slack-bot/app/bin/nvm-run pi"
EOF
chmod 600 ~/.config/claude-slack-bot/env
```

### 3. Install the daemon

The systemd unit is host-agnostic: it runs from a stable symlink
(`~/.local/share/claude-slack-bot/app`) so the same unit works regardless
of where the repo is cloned (see "Multi-host deployment" below). Run these
from inside your checkout — wherever it lives:

```bash
cd "$(git rev-parse --show-toplevel)"   # your checkout
uv venv && uv sync
# Point the stable symlink at this checkout:
mkdir -p ~/.local/share/claude-slack-bot
ln -sfn "$PWD" ~/.local/share/claude-slack-bot/app
mkdir -p ~/.config/systemd/user
cp systemd/claude-slack-bot.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now claude-slack-bot
systemctl --user status claude-slack-bot
```

Expected status: `active (running)`.

### 4. Install the agent hooks

```bash
cd "$(git rev-parse --show-toplevel)"
bash hooks/install.sh
bash hooks/install-codex.sh
bash hooks/install-gemini.sh
bash hooks/install-antigravity.sh
bash hooks/install-pi.sh
```

This installs the bridge hooks for Claude, Codex, Gemini, Antigravity, and pi:

- Claude: `~/.claude/settings.json`
- Codex: `~/.codex/hooks.json`
- Gemini: `~/.gemini/settings.json`
- Antigravity: the `claude-slack-bot` entry in `~/.gemini/config/hooks.json`
- pi: the extension `~/.pi/agent/extensions/claude-slack-bot.ts` (running pi sessions load it after `/reload`)

All five post the same event contract to the daemon and include an agent label.

### 5. Phone client

Install **Element X** on Android (or iOS). Log in as your human user against `chat.robinlunde.com`. On Android, install the **ntfy** F-Droid app first and point it at `https://push.robinlunde.com` so Element X picks ntfy as its UnifiedPush distributor on first login (no Google FCM needed). See `docs/plan-matrix-migration.md` §4 for the full push wiring.

## Usage

Send `/newCodex my-session` as a top-level Matrix message to open a new Codex pane in the
dedicated `ai` Zellij session. The bot types `rn my-session` after Codex starts, so the existing
hook names the conversation without sending the control prompt to the model. Use `/new my-session`
for Claude, `/newAgy my-session` for Antigravity, `/newPi my-session` for pi, and send `/help` or `/?` to list all commands.

1. Start your agent inside a Zellij pane
2. Claude: run `/rn my-session`; Codex, Gemini, Antigravity, and pi: the thread appears automatically
   Codex panes started through `agent-pane` post a ready message as soon as their
   session ID appears, so the thread is available before the first prompt.
3. Codex, Antigravity, and pi: optionally rename the thread with `rn my-session`; the hook blocks that control prompt from reaching the model. In pi, `/name my-session` renames the thread too
4. Type prompts in the agent; they mirror into the Matrix thread
5. From Element X (mobile or desktop), reply in the thread — the text is typed into the agent pane (the pane briefly takes focus)

For the local model, send `/local <prompt>` as a top-level message. Continue the conversation by
replying inside its thread. Responses stream through Matrix edits. History is kept on disk.
Only the configured human account (`MATRIX_USER_USER_ID`) can start, continue or delete a local
conversation; `/local`, `/del` and 🗑️ on a local thread from any other account are logged and
ignored.

### Local chat: setup and topology

Environment variables (in `~/.config/claude-slack-bot/env`):

```bash
LOCAL_LLM_BASE_URL=http://windows-host:8081/v1
LLAMA_API_KEY=...
MATRIX_USER_USER_ID=@robin:chat.robinlunde.com   # required for local chat
# LOCAL_LLM_TOOL_POLICY=~/.config/claude-slack-bot/local-llm-tools.json
# LOCAL_LLM_WEB_PROXY_PORT=9321
```

- `LOCAL_LLM_BASE_URL`: the host name `windows-host` is replaced at startup with the WSL default
  gateway (read from `/proc/net/route`), which is Windows in WSL2 NAT mode. Scheme, port and path
  are kept. Any other host is used as written.
- `LLAMA_API_KEY`: used only for the bot's own Matrix-side requests to llama-server.
- `MATRIX_USER_USER_ID`: the only account whose replies can answer tool approvals. The bot refuses
  to start with local chat enabled and this unset.
- `LOCAL_LLM_TOOL_POLICY`: permission file, see below.
- `LOCAL_LLM_WEB_PROXY_PORT`: port of the bot's web proxy on `127.0.0.1` (default 9321).

Traffic path for the llama.cpp web interface:

```
browser (Windows, LAN, Tailscale, phone)
  -> Windows 0.0.0.0:8080 (netsh portproxy)
  -> WSL 127.0.0.1:9321 (this bot's proxy; mirrors chats to Matrix)
  -> llama-server on Windows :8081 (from WSL: windows-host:8081)
```

The Windows firewall allows port 8081 only from 172.16.0.0/12. The proxy forwards the browser's own
`Authorization` header and never adds the API key; requests without valid credentials get
llama-server's 401 and are not mirrored.

Browser conversations are mirrored automatically: each browser conversation (identified by the web
UI's `X-Conversation-Id` header) maps to a Matrix thread containing its prompts, tool calls, tool
results and streamed responses. Each request is compared with the last browser history the thread
saw, so only new messages are posted; a regenerated answer or an edited earlier message is marked
with `↩️ changed in the browser`. The browser's history is persisted with the thread, so a reply in
Matrix can continue the conversation. Non-browser API requests are not mirrored unless they include
`X-Matrix-Mirror: true`.

The browser never waits on Matrix beyond a short bound: when the mirror cannot start within 5
seconds (homeserver slow or down) the request is proxied unmirrored, live edits of the answer run
beside the stream, and the final mirror update happens after the last byte was sent. Request
bodies up to 256 MiB (pasted images and files) are accepted.

Web thread headers use the same convention as agent sessions:
`🟢 Local: <title>  ·  llama.cpp Web UI`. A new thread initially uses `New Chat`, then the bot
edits it to the first non-empty line of the conversation's first user message. Prompts appear
inside the thread under the configured human Matrix identity. The thread header and model
responses are always sent by `AI-bot`.

### Local chat: tools and approvals

The model can call tools in a local thread. A tool call that is not auto-allowed is posted in the
thread and waits for an answer from the `MATRIX_USER_USER_ID` account:

- `y` or `yes` runs the call.
- `n` or `no` refuses it and stops the round.
- Any other text refuses the call and then becomes the next message to the model.

A bare `y`/`yes`/`n`/`no` sent while a turn is running but nothing waits for approval (for example
a second `y` to a request already answered) is answered with `🔐 nothing is waiting for approval`
and does not stop the turn. With no turn running it is an ordinary message to the model.

Messages from any other account in a local thread are logged and ignored: they neither answer
an approval nor start a model turn, because auto-allowed tools include shell access. The same
holds for `/local` from another account, and for `/del` or 🗑️ on a local thread. A pending approval is cancelled when the bot restarts,
when the browser sends a request for the same conversation, when a new turn starts in the thread,
or when the thread is deleted. A turn stops after 40 tool rounds.

When the browser continues a conversation that has a Matrix-side turn running, the browser's
history wins: the Matrix turn stops its model stream at once, lets a tool already running finish
(its output is still shown in the thread) and stores nothing more in the thread's history.

Permission file (`LOCAL_LLM_TOOL_POLICY`, default `~/.config/claude-slack-bot/local-llm-tools.json`):

```json
{"auto_allow": ["tool_name", "..."]}
```

Tools listed in `auto_allow` run without asking; every other tool, including unknown ones, asks.
The bot writes a default list when the file does not exist. The file is read once at startup:
restart the bot after editing it.

## Testing

```bash
cd "$(git rev-parse --show-toplevel)"
uv run pytest -v
uv run ruff check . && uv run ruff format --check .
shellcheck hooks/*.sh
```

Manual smoke test (with daemon running):

```bash
# 1. fake a session_start
curl -s -H 'content-type: application/json' \
  -d '{"v":1,"kind":"start","session_id":"smoke","cwd":"/tmp",
       "zellij_session":"main","zellij_pane_id":"0","resumed":false}' \
  http://127.0.0.1:8787/event

# 2. name it (this triggers the Matrix post)
curl -s -H 'content-type: application/json' \
  -d '{"v":1,"kind":"name","session_id":"smoke","name":"smoke-test"}' \
  http://127.0.0.1:8787/event

# 3. simulate a prompt
curl -s -H 'content-type: application/json' \
  -d '{"v":1,"kind":"prompt","session_id":"smoke","text":"hello"}' \
  http://127.0.0.1:8787/event

# 4. end the session
curl -s -H 'content-type: application/json' \
  -d '{"v":1,"kind":"end","session_id":"smoke","reason":"done"}' \
  http://127.0.0.1:8787/event
```

Then in Element X: reply to the thread; verify text appears typed into Zellij pane 0 (`zellij --session main attach` to view). Pane briefly steals focus — accepted cost.

## Deployment

`systemd --user` unit (`systemd/claude-slack-bot.service`). Restart-on-failure baked in. Logs:

```bash
journalctl --user -u claude-slack-bot -f
```

### Multi-host deployment

The bot runs on more than one machine whose clone lives at a different
path (canonical host: `~/git/priv/claude-slack-bot`; another at
`~/git/Private/AI-slack-conversation`). To keep a single tracked systemd
unit working everywhere, the unit references a per-host symlink rather
than a hard-coded checkout path:

```
~/.local/share/claude-slack-bot/app  ->  <this host's checkout>
```

Each host creates that symlink once (step 3 of Install). The tracked
`systemd/claude-slack-bot.service` is then identical on every host — no
per-host edits, no path-fix commits that break the other machine on the
next `git pull`. To move the daemon to a different checkout on a host,
just re-point the symlink and `systemctl --user restart claude-slack-bot`.

## Implemented features

- HTTP event endpoint at `http://127.0.0.1:8787/event`
- SQLite-backed session/event registry
- Matrix listener via `matrix-nio` `sync_forever` (no inbound port required)
- Top-level message per named session, thread per session lifetime (`m.thread` relations)
- Codex/Gemini auto-registration with names like `codex-project-abcdef12`
- Portable Codex and Antigravity rename prompt: `rn my-session`
- Antigravity sessions: the `SessionStart` hook opens the thread, the `PreInvocation` hook
  handles renames, and the transcript reader mirrors `transcript_full.jsonl` steps. Antigravity
  has no session-end hook, so the bot ends the session when the `agy` process exits
- Codex, Antigravity, and pi sessions end automatically when their agent process is gone
  (checked at startup and every 5 minutes)
- **Per-host Matrix rooms.** On startup the daemon resolves a room named after
  the machine's hostname (e.g. `Monster-Desktop`), creating and inviting you to
  it if it does not exist, and routes *all* providers there. Adding a daemon to
  a new machine needs no config — it provisions its own room — and removing one
  leaves the others untouched, which is what keeps work and private separate.
  Disable with `SLACKBOT_ROOM_BY_HOSTNAME=0`; override the name with
  `SLACKBOT_HOSTNAME`.
  Each daemon only acts on its own room: they all log in as the same bot account,
  so without this a `/new` typed in one host's room would spawn a pane on every host.
- Top-level session labels read `Provider: topic · cwd`, e.g.
  `🟢 Claude: ftp · /home/robin/git/priv/ftp`
- **Active chats stay at the bottom.** Matrix cannot reorder messages, so when a session
  gets a new prompt (typed in the pane or replied from Matrix) and five or more newer
  threads have started below its own in the room, it continues in a new thread at the
  bottom. The new thread opens with `⤴ continued from <link>`; the old one keeps its
  history, ends with `⤵ continues further down: <link>`, and its top-level reads
  `⤵ Provider: topic · cwd (moved down: <link>)`
- Messages render as GitHub-style markdown (`markdown-it-py`): tables, lists, code blocks and
  strikethrough, also when a table or list follows a text line directly, as agents write them.
  Raw HTML in agent text shows as text
- **Thread deletion.** React 🗑️ on a thread's top-level message, or reply `/del`
  (or `/delete`) inside the thread. Both redact the root and every descendant
  (replies, edits, reactions) server-side for all clients, and clear the
  session's registry binding so a still-live session opens a fresh thread next
  time. The bot holds PL100 in rooms it created, so it can redact any sender's
  events. Note this is *redaction*, not a database purge: content is gone but
  an empty tombstone event remains, which only a Continuwuity server admin can
  remove.
- Optional per-agent Matrix rooms via `MATRIX_ROOM_ID_CLAUDE`, `MATRIX_ROOM_ID_CODEX`,
  `MATRIX_ROOM_ID_GEMINI`, `MATRIX_ROOM_ID_ANTIGRAVITY` (only consulted when per-host routing is disabled)
- Event buffering for prompts that arrive before naming
- Resume detection: same `session_id` → flips top-level back to 🟢
- Name reclaim: new session adopting an existing name reuses the same thread
- Reply routing: thread reply → `zellij action write-chars` into the originating pane
- ✅/⚠️/🚫 Unicode reactions confirming delivery state
- Claude's AskUserQuestion forms are posted to the thread by a `PreToolUse` hook (`hooks/question.sh`). Each reply answers the next question (option number, `1,3` for pick-any, or your own words, also on pick-any questions) and the bot names the next one; several answers can go in one reply, one per line or as numbers on one line. `cancel` dismisses the form. Replies are turned into the form's key presses
- `/new <name>` top-level command spawns a new CC pane and types `/rn <name>` into it
- `/newCodex <name>` top-level command spawns a Codex pane and types `rn <name>` into it
- `/newAgy <name>` top-level command spawns an Antigravity pane and types `rn <name>` into it
- `/newPi <name>` top-level command spawns a pi pane started as `pi --name <name>`; nothing is
  typed into the pane, so it cannot mix with keystrokes in whichever pane has focus
- pi sessions: the bridge is a pi extension (`hooks/pi/claude-slack-bot.ts`). It sends prompt
  and response text in its events (pi has no transcript the daemon tails), intercepts `rn NAME`
  in pi's `input` event, renames on pi's `/name` or `/rename`, and reports the session end itself
  (a sandbox with its own pid namespace, such as pi-box, sets `SLACKBOT_AGENT_PID` to a process
  the daemon can see). The model's thinking is posted as a quoted `[Pi] 💭` message before
  each reply (redacted thinking is skipped). Only interactive pi sessions get a thread: print runs (`pi -p`), JSON
  runs (subagents) and RPC runs post nothing, since a Matrix reply has no pane to go to
- `/resume <name>` reopens a Claude session the registry knows by session id, in that
  session's own folder, so its Matrix thread re-binds; unknown names fall back to
  `claude --resume <name>` from the home folder
- `/new`, `/newCodex` and `/resume` reply `❌ Failed to spawn …` instead of ✅ when the agent
  command exits right after starting (e.g. it is not on the `ai` Zellij session's PATH)
- `/local <prompt>` starts a file-backed local-model conversation and streams responses through
  Matrix message edits; only the configured human account can start or delete one
- Local chat through llama.cpp's authenticated API; `windows-host` in `LOCAL_LLM_BASE_URL` resolves
  to the WSL default gateway
- Local-model tool calls with Matrix approvals (`y`/`n` from the configured human account), a
  file-based auto-allow list, and a 40-round limit; pending approvals are cancelled on restart,
  browser activity, a new turn, or deletion
- Browser conversations through the web proxy are mirrored into Matrix threads
- Tool results longer than 8000 characters, from the browser or Matrix, reach the model as their
  first 7500 characters plus a note; all parts are saved to
  `~/llm-work/.tool-output/<id>/part-NN.txt` (`/work/...` in the `llm-sandbox` container) so the
  model reads the rest with `read_file`, one part per call. Parts are deleted after a week.
- `/help` or `/?` lists every bot command — top-level, or inside a thread (where it is answered in the thread instead of being typed into the pane)
- **Dedicated `ai` zellij session for agent panes.** `/new`, `/newCodex`, `/newAgy`, and `/newPi` spawn into the
  `ai` session by default, never touching your `main` workspace. The `ai`
  session must be running — install `systemd/zellij-ai.service`
  (`systemctl --user enable --now zellij-ai`) for the always-on path, or
  run `zellij --session ai` in any pane once and press Ctrl+q to detach.
  The bootstrap prepends `$HOME/bin` to `PATH`, so host wrappers such as
  `$HOME/bin/codex` supply the model and permission policy. Override the Codex
  command with `SLACKBOT_NEW_CODEX_PANE_COMMAND`, the Antigravity command with
  `SLACKBOT_NEW_AGY_PANE_COMMAND`, and the pi command with `SLACKBOT_NEW_PI_PANE_COMMAND`. If `ai` is down when a new-pane
  command fires, the bot posts a clear error pointing at the bootstrap command.
  The session name is configurable via `SLACKBOT_NEW_PANE_ZELLIJ_SESSION`.
  Existing `ai` sessions retain their original environment; after installing an
  updated bootstrap, recreate the session when no agent panes are active.
- Idempotent hook installer

## Planned features

- Multi-session-per-project disambiguation (currently 1:1 enforced)
- Matrix slash commands beyond `/new` (`/cc-list`, `/cc-mute`, `/cc-status`)
- Verbose mode posting individual tool calls
- Truncation-with-link for very long responses
- **Multi-stage answer support.** CC's `AskUserQuestion` is multi-stage:
  pick an option, then provide a follow-up answer in a subsequent prompt.
  The bot currently treats every Matrix reply as a single typed string into
  the pane, so a user replying with the full answer in one go can miss the
  intermediate "pick an option" step. Tracking the pending question state
  per session and routing replies through stages is open work.
- Optional E2EE (requires `matrix-nio[e2e]` + libolm + per-device key
  management). Out for v1 because the homeserver is on the LAN.

## Worker model

The daemon uses a worker-per-conversation model. Each `cc_session_id` owns
an asyncio Task + Queue + per-worker uuid-dedup set. A `TranscriptReader`
tails the JSONL file CC writes; new user/assistant messages flow into the
worker, which decides whether to mirror them to Matrix (skipping uuids
already posted, suppressing echoes from Matrix-driven deliveries).

A `ReplyRouter` enqueues incoming Matrix thread replies into the matching
worker. The global `ZellijActuator` still owns a single `asyncio.Lock` so the
three-call `focus → write-chars → Enter` sequence is atomic across workers.

`session_is_alive` is the only liveness gate. It scans `/proc/*/cmdline`
for the session id (exact argv token) or `--resume <name>` (adjacent argv
tokens), with a 10s TTL cache and the scan offloaded to `asyncio.to_thread`.
The registry's `status` column is diagnostic only.

systemd watchdog: the unit is `Type=notify`; daemon calls `sd_notify`
on startup (`READY=1`), every 60s, and on every received Matrix sync
response. `WatchdogSec=600` so a hung daemon gets restarted within 10
minutes.

After upgrading, restart your CC sessions once so the new `session_start.sh`
runs and writes `transcript_path` into the registry. Existing rows without
`transcript_path` keep working (the transcript reader isn't attached, but
Matrix replies still deliver and notifications still mirror).

## Migrated from Slack (2026-05-29)

This bot started life on Slack Socket Mode. After repeated silent-event-drop
incidents (`slack-sdk` issue [#1379](https://github.com/slackapi/python-slack-sdk/issues/1379)
and friends) the transport was swapped for self-hosted Matrix per
`docs/plan-matrix-migration.md`. The Slack-specific modules (`slack_io.py`,
`slack_poller.py`, `slack_commands.py`) were deleted per the
"replace, don't deprecate" policy; the worker model, transcript reader,
registry, liveness check, and Zellij actuator carried over unchanged.

The registry schema renamed `slack_channel` → `matrix_room_id` and
`slack_thread_ts` → `matrix_thread_root`. On first start the new daemon
detects a legacy DB and drops it, logging a warning — old Slack thread
IDs would be meaningless under Matrix anyway. There is no two-way
backwards-compat shim; if you ever need the Slack version back, check out
the last pre-migration commit on `main`.

## Claude Sessions

| Session | Summary | Date |
|---------|---------|------|
| `pi-local-qwen` | Made the pi bridge work from the pi-box sandbox: `SLACKBOT_AGENT_PID` for the session's process, and `/newPi` starts the sandboxed `pi`. | 2026-12-29 |
| `pi-airesume-support` | Integrated Pi native resume into airesume in /home/robin/git/priv/claude-session-organizer and added the /rename alias to the Pi bridge. | 2026-12-29 |
| `ai-chatbot` | Mirrored Pi's thinking into Matrix as quoted 💭 messages before each reply. | 2026-12-31 |
| `ai-chatbot` | Switched Matrix rendering to markdown-it-py so tables and lists that follow a text line directly (as Pi writes them) render instead of showing as plain text. | 2026-12-31 |
| `ai-chatbot` | Made a session whose thread has scrolled out of view continue in a new thread at the bottom of the room on its next prompt, and deleted 38 old test and agent-started threads. | 2026-12-30 |
| `ai-chatbot` | Limited pane recovery to Claude, so a new Codex, Gemini, agy or pi session in a reused pane gets its own thread instead of an old one; `rn` in a fresh pi session now shows a new thread. | 2026-12-29 |
| `ai-chatbot` | Added the pi coding agent bridge: a pi extension, `/newPi`, and `bin/nvm-run` for nvm CLIs started from the service. | 2026-12-29 |
| `ai-chatbot` | Deployed the Antigravity (`agy`) bridge on Monster-Desktop and verified it end to end; made each daemon ignore other hosts' rooms so commands no longer run on every host. | 2026-12-29 |
| `ai-chat` | Fixed `/delete` stalls, renamed threads on Codex `$rn`, ended stale Codex sessions, and added the Antigravity (`agy`) bridge with `/newAgy`. | 2026-12-29 |
| `matrix-codex-prestart` | Made new Codex panes create a usable Matrix thread before the first prompt and report Matrix send errors clearly. | 2026-12-23 |
| `matrix-chatws-node-path` | Fixed the Codex launcher to expose its selected NVM Node directory to Codex when Matrix starts a pane with the service PATH. | 2026-12-23 |
| `local-llm` | Mirrored every llama.cpp web UI chat (incl. tool calls) into Matrix threads and let Matrix replies continue them with llama-server's tools, gated by a permission file and `y`/`n` approvals from Robin only; removed the 4B/idle-unload setup; port 8080 now goes through the bot proxy (Host header passed through for llama-server's same-origin tool check). | 2026-12-21 |
| `matrix-local-llm-debug` | Traced "❌ delivery failed: session has no pane info" in the `local-llm` thread to the session being resumed from a remote shell outside Zellij (no `ZELLIJ_*` env in its hooks); fixed `/resume` hanging on "No sessions match" by resuming registry-known Claude sessions by id from their own folder; replaced the dead notification-based AskUserQuestion mirroring with `PreToolUse`/`PostToolUse` hooks so multi-question forms can be answered from Matrix. | 2026-12-20 |
| `local-llm-response-debug` | Traced the unanswered 09:32 Matrix reply in the `local-llm` Claude thread to a stale Zellij pane and PID; the bot acknowledged delivery without a transcript prompt. | 2026-12-20 |
| `heatpump-ha-codex` | Installed and debugged SmartIR for the Toshiba heat pump, normalized the learned BroadLink commands, and added paired 24/26 °C normal and High Power scripts and dashboard buttons. | 2026-12-17 |
| `ConvoAnalysis` (pane 21) | A reused Zellij pane id rebound a `/new heatpump-HA` spawn to the 3-month-old ConvoAnalysis thread; limited pane-based auto-recovery to predecessors active in the last 6 h, kept this debugging session on ConvoAnalysis, renamed the Codex pane to `heatpump-HA-codex`, and spawned a fresh `heatpump-HA` Claude pane; fixed `/newCodex` (absolute `SLACKBOT_NEW_CODEX_PANE_COMMAND`) and Matrix replies never submitting in Codex (pause before Enter to clear its 120 ms paste window), made a failed pane spawn reply ❌ instead of ✅, and started new panes in the home folder. | 2026-12-16 |
| `monster-desktop-chat-debug` | Diagnosed failed `/newCodex` spawning, stale-pane thread rebinding, and Codex instruction leakage in the Monster-Desktop Matrix room. | 2026-12-16 |
| `deploy-latest-ai-chatbot` | Pulled `ai-zellij-session` through `ebcdbb0`, synced dependencies, installed current systemd/bootstrap files, restarted the Matrix bot, and verified `/healthz`. | 2026-12-02 |
| `gemini-cli-fix` | Reinstalled stale May-25 Gemini bridge hooks via `hooks/install-gemini.sh` so Gemini sessions mirror into Matrix again. | 2026-11-21 |
| `ai-chatbot-codex` | Added `/newCodex` for named Codex panes and exposed `$HOME/bin` to the dedicated `ai` Zellij session. | 2026-11-08 |
| `ai-chatbot` | Added per-host Matrix rooms (hostname-named, auto-provisioned, all providers) with `Provider: topic · cwd` labels, and thread deletion via 🗑️ reaction or `/del` (redacts root + all descendants, clears the registry binding). Froze `main` as a stale baseline; `ai-zellij-session` is the living branch. | 2026-09-05 |
| `matrix-thread-replies` | Fixed direct prompt/response hook fallback so Codex assistant replies mirror into the bound Matrix thread when transcript tailing is unavailable. | 2026-06-08 |
| `obsidian-publish-rule` | Added a global `ExitPlanMode` hook that publishes plans to Obsidian `for_evaluation/<project>/` for mobile review, plus `reconcile_plans.py` for manual copy-back, and a CLAUDE.md rule. Source lives in `homelabs/Obsidian/plan-review/`, symlinked into `~/.claude/hooks/`. | 2026-05-30 |
| `matrix-port` | Ported the daemon from Slack to Matrix (matrix-nio): replaced `slack_io`/`slack_poller`/`slack_commands`, renamed registry schema, rewrote `__main__` around `sync_forever`. | 2026-05-29 |
| `debug-gemini-routing` | Fixed `rn` blocking for Gemini and verified Slack reply routing via trace logs. | 2026-05-25 |
| `fix-rn-blocking` | Fixed `rn` command not blocking for Gemini; added debug logging to reply router. | 2026-05-25 |
| `run-testing` | Ran full test suite to verify project health; all 57 tests passed. | 2026-05-25 |
| `test-conversation` | Confirmed the Codex session wiring and explained the rename hook block message. | 2026-05-25 |
| `codex-auto-register` | Added Codex/Gemini auto-registration and a portable `rn name` rename prompt. | 2026-05-25 |
| `agent-prefix-routing` | Added Claude/Codex/Gemini labels, optional per-agent channels, and installers for all three agents. | 2026-05-25 |
| `repo-feature-implementation` | Assessed Codex compatibility for the existing Slack/Zellij hook bridge. | 2026-05-25 |
| `slackbot-claude` | Brainstormed, wrote design spec, wrote 15-task plan, implemented all tasks | 2026-05-24 |
