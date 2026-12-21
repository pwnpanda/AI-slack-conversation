# Local LLM in Matrix: Mirror Every Chat, Full Tools Design

## Intent

Robin runs a large local model (Qwen4-35B-A3B, llama.cpp `llama-server`, Windows host, see
`H:\llm\README.md`) and chats with it through llama.cpp's built-in web UI ("Llama Chat") from
his PC and phone, about 99% of the time on port 8080. He wants **all chats in one place**:
every conversation should appear in Matrix, and a conversation should be continuable from its
Matrix thread **with the same tools the web UI has**, including the built-in sandbox tools.

The bot already has the pieces for a small local model (Qwen3.5-4B): a reverse proxy that
mirrors web-UI chats into Matrix threads (`local_llm_proxy.py`), a Matrix-side chat
controller (`local_chat.py`), a history store (`local_chat_store.py`) and a streaming client
(`local_llm_client.py`). This design points them at the large model, adds the tool loop, and
removes what no longer fits.

## Goals

- Every web-UI conversation, from any device, is mirrored into its own Matrix thread:
  prompts, streamed answers, **and the tool calls the browser runs with their results**.
- Replying in a mirrored thread (or a `/local` thread) continues the conversation with the
  full tool set that llama-server offers (today 14 tools: 8 built-in sandbox tools plus the
  escape-hatch MCP tools `wsl_exec`, `wsl_exec_ask`, `wsl_sudo_ask`, `windows_exec`,
  `windows_exec_ask`, `toolbox_install`).
- Tool approvals follow the same rules Robin uses in the browser (approach A below).
- The web UI keeps working exactly as before at the same URL and port, with the same API key.

## Non-goals

- Syncing Matrix-side continuations back into the browser. The browser keeps its own copy of
  each conversation; turns added from Matrix exist only in the thread and the bot's history.
- Mirroring images or other non-text content. Image parts are skipped; text parts are kept.
- Showing the model's reasoning ("thinking") stream in Matrix. Only answer text, tool calls
  and tool results are shown.
- Mirroring non-browser API traffic (scripts, curl). Existing rule kept: only browser
  requests, or requests with `X-Matrix-Mirror: true`, are mirrored.

## Anti-goals (would make this a failure even if it works)

- A tool that asks in the browser runs **without asking** from Matrix. The bot calls
  `POST /tools` with the API key, which never prompts, so the bot's approval step is the only
  gate besides the hatch's allow/block lists.
- Duplicated prompts in a thread: one browser turn with tool calls makes several
  `/v1/chat/completions` requests; the thread must still show the user's prompt once.
- Any model unloading or idle handling. The model is always loaded; that feature is removed,
  not disabled.
- Being able to reach llama-server directly from the LAN or Tailscale, bypassing the mirror.

## Constraints

- llama-server tool interface (verified 2026-12-20 on build b13368):
  - `GET /tools` returns a list; each entry has `tool` (name), `display_name`, `type`,
    `permissions`, and `definition` (an OpenAI-style `{"type": "function", "function":
    {...}}`), ready to pass as `tools` to `/v1/chat/completions`.
  - `POST /tools` with `{"tool": "<name>", "params": {...}}` runs the tool and returns
    `{"plain_text_response": "..."}`, or `{"error": "..."}` for a refusal (for example a
    hatch blocklist hit). Both need `Authorization: Bearer <key>`.
- llama-server keeps no conversations; the browser sends the full history every request.
- The model has 65,536 tokens of context per slot. The store's current 12,000-character
  history cap (made for the 4B model) must grow accordingly.
- The bot runs in WSL (NAT networking); llama-server and the web clients are on Windows.
  The proxy listens in WSL; Windows reaches WSL's `127.0.0.1` via WSL localhost forwarding.
- The Windows-side runtime files (launcher, key, hatch) live in `C:\ProgramData\llm` and change
  only through Robin's elevated `deploy-protected.ps1` (sources in `H:\llm`).
- Repo conventions: Python 3.13, `uv`, `ruff`, pytest, Google docstrings, functions ≤100
  lines, logging on by default.

## Approaches (decided)

How tools run is not in question: the bot runs the same loop the browser runs, through
llama-server's own `GET /tools` / `POST /tools`, so every tool works without being
reimplemented. Approaches differed in **when the bot asks Robin**:

- **A. Same rules as the web-UI settings (chosen).** A permission list in the bot: tools that
  are "always allow" in the browser run immediately; the rest post an approval request in the
  thread. Matches Robin's browser setup; long sandbox sessions don't flood the phone.
- B. Ask for every call. Simplest and strictest, but 10–30 approvals for a typical sandbox
  task on a phone. Rejected.
- C. Reuse the browser's settings. Impossible: they live in each browser's localStorage.

Robin also chose to mirror the browser's own tool calls into the thread.

## Design

### 1. Network path (Windows side, in `H:\llm`, deployed via `deploy-protected.ps1`)

```
phone / browser ──► Windows :8080 ──(portproxy)──► WSL 127.0.0.1:9321 bot proxy
                                                        │  └─► Matrix thread per conversation
                                                        ▼
                                  llama-server on an internal port (e.g. 8081)
```

- llama-server moves from `0.0.0.0:8080` to an internal port. It must be reachable from WSL
  but **not** from the LAN or Tailscale. The existing firewall rule "llama-server 8080" opens
  8080 to everyone; the new internal-port rule (if one is needed) must be scoped to WSL only.
- Windows port 8080 forwards to the bot proxy (e.g. `netsh interface portproxy` to
  `127.0.0.1:9321`). One elevated step.
- The proxy keeps passing `Authorization` through untouched, so llama-server still enforces
  the API key for every client.
- Left to the builder: the exact internal port, how WSL addresses the Windows host (the NAT
  gateway IP changes between boots, so `LOCAL_LLM_BASE_URL` must not hard-code it), and the
  firewall scoping, as long as the anti-goal "no direct LAN/Tailscale access" holds and is
  tested from another tailnet device.

### 2. Removing the small-model setup and idle unloading

The bot now serves the large Windows model only. Remove entirely (replace, don't deprecate):

- Idle warning, `DO NOT CLEAR CACHE` veto, `keep_alive`, `is_sleeping`, `monitor_idle`, the
  idle-state store methods and `idle-state.json` handling, and the idle config variables.
- The Qwen3.5-4B setup: `docs/local-model.md`, `scripts/install-local-model-service.sh`,
  `systemd/llama-server.service`, and README sections that describe them.
- The 4B-specific request settings in the client (`temperature: 0.2`, `max_tokens: 1024`)
  and the terse system prompt. Matrix-side requests use the server's defaults (the launcher
  sets the recommended sampling) and no extra system prompt, so the model behaves as in the
  browser. *(Builder's call taken here: no system prompt. If the web UI sends one, matching
  it is acceptable.)*

### 3. History store

- Store full OpenAI-style messages, not just `{role, content}` text: assistant messages keep
  `tool_calls`; tool results are stored as `role: "tool"` with `tool_call_id`.
- History budget sized for 64k tokens (on the order of 150,000 characters), dropping the
  oldest whole turns first. A turn is never cut between a tool call and its result.
- Existing thread files from the 4B era may be read as plain text history; no migration code
  beyond what loading already tolerates.

### 4. Tool loop for Matrix replies

On a reply in a local thread (mirrored or `/local`):

1. Append the user message; fetch the tool list (`GET /tools`) and send history + `tools` to
   `/v1/chat/completions` with streaming.
2. Stream answer text into one Matrix message (existing edit-in-place behaviour).
3. If the model returns tool calls, for each call in order:
   - **Auto-allowed tool:** run it via `POST /tools`, post a compact "🔧 tool + arguments"
     line and the result (truncated for Matrix, full text kept in history).
   - **Approval tool:** post an approval request showing the tool, its arguments (for
     `*_exec*` the exact command and `cwd`), and how to answer. Wait for Robin's reply.
     `y` runs it; `n` refuses and the model receives "Robin declined this call".
4. Send the tool results back to the model and repeat from step 2 until the model answers
   without tool calls.

Rules:

- **Permission list**, file-based and editable, so an agent or Robin can change it without
  code: auto-allow `read_file`, `file_glob_search`, `grep_search`, `exec_shell_command`,
  `background_task`, `write_file`, `edit_file`, `get_info`, `wsl_exec`, `windows_exec`.
  Everything else asks, **including any tool not in the list** (new MCP tools ask by default).
- Approval replies: `y`/`yes` and `n`/`no`, case-insensitive. Any other text while an
  approval is pending counts as **no**, and that text is then sent to the model as Robin's
  next message (so "no, use the sandbox instead" works). *(Builder's call taken here.)*
- A pending approval survives a bot restart: it is persisted with the thread; after a restart
  the request is re-posted (or the thread says it was cancelled). Builder decides which, as
  long as nothing runs without a fresh `y`.
- **Only Robin can approve.** Approval replies count only from Robin's configured human Matrix
  user; anyone else's reply in the thread is ignored for approvals (and logged).
  *(Builder's call taken here.)*
- **Declining stops the round.** The model may return several tool calls at once. When Robin
  answers `n` (or other text) to one of them, that call and every call after it in the same
  round, **including auto-allowed ones**, are not run; each gets the result "not run: Robin
  stopped this round" so the API has a result for every call id. Calls already run earlier
  in the round keep their real results. *(Builder's call taken here: safest reading of "no".)*
- **No expiry.** A pending approval waits until answered. It is cancelled (shown as
  "cancelled" in the thread, nothing runs) when the browser continues that conversation or
  when Robin starts a new turn there. *(Builder's call taken here.)*
- **Per-conversation locking.** Each conversation has its own lock; waiting for an approval
  must never block other local threads or the reply that answers it.
- A runaway guard: at most N tool rounds per reply (e.g. 40), then stop and say so in the
  thread.
- A refused `POST /tools` (`{"error": ...}`) is passed to the model as the tool result and
  shown in the thread.

### 5. Mirroring browser turns, including tool calls

- A browser turn with tools produces several `/v1/chat/completions` requests with growing
  history. The proxy compares each request's history with what the thread already holds and
  posts **only what is new**: the user prompt once, then each assistant tool call and tool
  result as it appears, then the streamed final answer.
- The proxy reads `tool_calls` from the streamed response deltas as well as `content`, so a
  turn that ends in a tool call is recorded.
- Conversation identity: the current code uses the `X-Conversation-Id` header. **Verify first**
  that the current Llama Chat web UI sends it; if not, the builder chooses a stable key (for
  example derived from the first user message plus its timestamp, or an id the UI sends in
  the body) and documents it.
- When a mirrored conversation is continued from Matrix and later again from the browser, the
  browser's history wins: the stored history is replaced by the browser's copy and only the
  new tail is posted.
- **Diff against the last browser snapshot**, kept per conversation separately from the
  Matrix-side history. If the browser's history is not an extension of that snapshot
  (regenerate, or an edited earlier message), post a short `↩️ changed in the browser` note
  and then the browser's messages from the first point where they differ.
  *(Builder's call taken here.)*
- **Browser and Matrix at the same time.** A browser request for a conversation that has a
  Matrix-side loop running or an approval pending cancels the Matrix side: a pending approval
  is marked cancelled (never run later, even if `y` arrives), and a running loop stops after
  the tool call in flight. The browser turn then proceeds normally. *(Builder's call taken
  here.)*

### 6. Matrix presentation

- Thread header unchanged: `🟢 Local: <title>  ·  llama.cpp Web UI` (or `/local`).
- Tool activity as short messages from the bot account, e.g.
  `🔧 exec_shell_command · nmap -sV 10.0.30.1` followed by the (truncated) output in a code
  block; approval requests start with `🔐` and end with "reply `y` to run, `n` to refuse".
- Prompts typed in the browser appear under Robin's Matrix identity, as today.

## Testing expectations

- Unit tests for: history diffing (no duplicate prompts across tool rounds), tool-call
  parsing from streamed deltas, the permission list (unknown tools ask), approval reply
  handling (`y`, `n`, other text), the round limit, and history budgeting that never splits
  a call from its result.
- A test proving that no `POST /tools` happens for an approval tool without a `y`.
- End to end on the real setup: a browser chat with a sandbox tool call shows prompt once,
  tool call, result and answer in Matrix; a Matrix reply runs a sandbox tool unprompted and
  asks before `wsl_exec_ask`; port 8080 works from LAN, Tailscale and the PC; the internal
  llama-server port is not reachable from another tailnet device.

## Left to the builder

Internal port number and Windows-host addressing from WSL; firewall/portproxy mechanics;
permission-list file location and format; message formatting details and truncation limits;
how a pending approval is re-presented after a restart; the conversation-identity fallback
if the header is missing; module structure inside the bot.
