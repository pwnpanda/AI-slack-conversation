# Local LLM Matrix Mirror with Tools Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Mirror every llama.cpp web-UI chat (including tool calls) into Matrix and let Matrix replies continue it with all llama-server tools, approvals in the thread.

**Architecture:** The bot's existing aiohttp proxy becomes the only public entrance (Windows :8080 → WSL proxy → llama-server on an internal port). A shared SSE accumulator parses answer text and tool calls for both the proxy and the bot's own client. Matrix replies run the browser's tool loop through llama-server's `GET /tools` / `POST /tools`, gated by a file-based permission list and `y`/`n` approvals.

**Tech Stack:** Python 3.13, asyncio, aiohttp (already a dependency), matrix-nio, pytest, ruff, uv. Windows side: llama.cpp b13368, PowerShell, `netsh interface portproxy`.

**Spec:** `docs/superpowers/specs/2026-12-20-local-llm-matrix-tools-design.md`

## Global Constraints

- No new Python dependencies.
- Functions ≤100 lines, cyclomatic complexity ≤8, ≤5 positional params, 100-char lines, absolute imports, Google docstrings on non-trivial public APIs.
- Logging via `logging`, on by default (existing `logging_setup`).
- Run before every commit: `uv run --frozen ruff check src tests && uv run --frozen ruff format --check src tests && uv run --frozen pytest -q`.
- Auto-allowed tools (default list, verbatim): `read_file`, `file_glob_search`, `grep_search`, `exec_shell_command`, `background_task`, `write_file`, `edit_file`, `get_info`, `wsl_exec`, `windows_exec`. Every other tool, including unknown ones, asks.
- Approval replies: `y`/`yes` run, `n`/`no` refuse (case-insensitive, trimmed). Any other text = refuse, then that text is Robin's next message.
- Only `cfg.matrix_user_user_id` (Robin's human account) may answer approvals.
- Declining stops the round: the declined call and every later call in that round get the result `not run: Robin stopped this round`.
- Tool-round limit per reply: 40.
- History budget: 150,000 characters, dropping oldest whole turns; a turn starts at a `user` message, so a tool call is never separated from its result.
- No model unloading or idle handling anywhere.
- Web UI conversation identity: header `X-Conversation-Id`, value `<conversation id>::<model>` (verified in the shipped web UI: sent on every streamed completion).
- Model name for Matrix-side requests: `qwen4-35b-a3b` (the server's `--alias`).

## Review Focus

1. The browser re-sends an earlier assistant message in a different shape (content as a list of parts, `reasoning_content` present or stripped) → must not count as "changed in the browser". Test in Task 6.
2. The model returns two tool calls in one response, streamed interleaved by `index` → both calls assembled correctly. Test in Task 2.
3. The model sends tool arguments that are not valid JSON → no `POST /tools`; the model gets `invalid arguments: <error>` as the result. Test in Task 4.
4. A tool returns a huge output (1 MB file read) → the Matrix message is truncated to 3,500 characters and the stored tool result to 20,000 characters, both with a `… [N chars cut]` marker. Tests in Tasks 3 and 4.
5. The bot restarts while an approval is pending → after restart nothing runs on a late `y`; the thread says the approval was cancelled. Test in Task 5.

---

### Task 1: Remove the small-model setup and idle unloading

**Files:**
- Modify: `src/slackbot/local_chat.py` (remove `_KEEP_CACHE_PHRASE`, `_SYSTEM_PROMPT`, idle fields, `monitor_idle`, `check_idle`, `_handle_cache_veto`, `_record_activity`, `_restore_idle_state`, `_persist_idle_state`; `_LlamaProto` loses `keep_alive`/`is_sleeping`)
- Modify: `src/slackbot/local_llm_client.py` (remove `keep_alive`, `is_sleeping`, `temperature`, `max_tokens`)
- Modify: `src/slackbot/local_chat_store.py` (remove `load_idle_state`, `save_idle_state`, `clear_idle_state`)
- Modify: `src/slackbot/config.py` (remove `idle_warning_seconds`, `idle_grace_seconds`; default `model` → `qwen4-35b-a3b`)
- Modify: `src/slackbot/__main__.py` (drop `monitor_idle` task and idle kwargs)
- Delete: `docs/local-model.md`, `scripts/install-local-model-service.sh`, `systemd/llama-server.service`
- Modify: `README.md` (remove 4B/idle/`DO NOT CLEAR CACHE` text; requirement line becomes "Optional local chat: llama.cpp `llama-server` with tools, see `H:\llm\README.md`")
- Modify: `src/slackbot/matrix_commands.py` help text if it mentions the veto
- Test: `tests/test_local_chat.py`, `tests/test_local_llm_client.py` (delete idle/veto/keep-alive tests)

**Interfaces:**
- Produces: `LocalChatManager(client, store, matrix, edit_interval_seconds=0.75)`; `LocalLlamaClient(base_url, api_key, model)`.

- [ ] **Step 1:** Delete the idle/veto/keep-alive tests; add `test_stream_request_has_no_sampling_overrides`: the JSON body the client posts has no `temperature` and no `max_tokens` keys, and `model == "qwen4-35b-a3b"` when built from default config.
- [ ] **Step 2:** Run `uv run --frozen pytest tests/test_local_llm_client.py -q`; expect FAIL (keys still present).
- [ ] **Step 3:** Remove the code and files listed above. `rg -n -i 'idle|keep_alive|is_sleeping|DO NOT CLEAR|qwen3.5|install-local-model' src tests README.md systemd scripts docs` must return nothing relevant afterwards.
- [ ] **Step 4:** Full check command from Global Constraints; expect PASS.
- [ ] **Step 5:** Commit `Remove the small local model setup and idle unloading`.

### Task 2: Shared stream accumulator (answer text + tool calls)

**Files:**
- Create: `src/slackbot/local_llm_stream.py`
- Modify: `src/slackbot/local_llm_proxy.py` (replace `_consume_sse` with the accumulator)
- Test: `tests/test_local_llm_stream.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class ToolCall: id: str; name: str; arguments: str` (raw JSON text)
  - `class StreamAccumulator` with `feed(chunk: str) -> str` (returns newly added answer text), properties `content: str`, `tool_calls: list[ToolCall]` (ordered by stream `index`), and `assistant_message() -> dict[str, Any]` (OpenAI message: `role`, `content`, and `tool_calls` in `{"id","type":"function","function":{"name","arguments"}}` form when present).

- [ ] **Step 1:** Tests: `test_text_split_across_chunks` (a `data:` line split over two `feed` calls yields the full text once); `test_two_interleaved_tool_calls` (deltas for index 0 and 1 alternate, names and argument fragments interleave → two `ToolCall`s with complete `arguments` `{"command":"ls"}` and `{"path":"/etc/hosts"}`); `test_reasoning_content_ignored`; `test_done_and_garbage_lines_ignored`; `test_assistant_message_shape`.
- [ ] **Step 2:** Run; expect FAIL (module missing).
- [ ] **Step 3:** Implement. Tool-call deltas arrive as `choices[0].delta.tool_calls[*]` with `index`, optional `id`, `function.name`, `function.arguments` fragments; concatenate per index.
- [ ] **Step 4:** Point the proxy's streaming path at the accumulator; existing `tests/test_local_llm_proxy.py` must still pass. Run full check; PASS.
- [ ] **Step 5:** Commit `Parse tool calls from llama.cpp streams`.

### Task 3: History store for full messages, snapshots and pending approvals

**Files:**
- Modify: `src/slackbot/local_chat_store.py`
- Test: `tests/test_local_chat_store.py` (create)

**Interfaces:**
- Produces (all on `LocalChatStore(directory: str, max_history_chars: int = 150_000)`; messages are `dict[str, Any]` OpenAI messages):
  - `append_message(room_id, thread_root, message: dict[str, Any]) -> None` (replaces `append`)
  - `replace_messages(room_id, thread_root, messages: list[dict[str, Any]]) -> None`
  - `recent_messages(room_id, thread_root) -> list[dict[str, Any]]`
  - `browser_snapshot(room_id, thread_root) -> list[dict[str, Any]]` / `save_browser_snapshot(room_id, thread_root, messages) -> None`
  - `pending_approval(room_id, thread_root) -> dict[str, Any] | None` / `save_pending_approval(room_id, thread_root, pending: dict[str, Any]) -> None` / `clear_pending_approval(room_id, thread_root) -> None`
  - `pending_approvals() -> list[tuple[str, str, dict[str, Any]]]` (all threads with one; used at startup)
  - `TOOL_RESULT_LIMIT = 20_000`; `store_tool_result(text: str) -> str` truncates with `… [N chars cut]` in the middle.

- [ ] **Step 1:** Tests: `test_budget_drops_whole_turns` (history user/assistant+tool_calls/tool/assistant ×N over 150,000 chars → result starts with a `user` message and contains every `tool` message whose call it contains); `test_single_huge_turn_kept` (one turn above budget is still returned whole); `test_old_text_only_files_load` (a 4B-era file with `{role, content}` messages loads unchanged); `test_snapshot_and_pending_roundtrip`; `test_pending_approvals_lists_all`; `test_store_tool_result_truncates` (1,000,000 chars → ≤20,100 chars, contains `chars cut`).
- [ ] **Step 2:** Run; FAIL.
- [ ] **Step 3:** Implement. Size of a message = length of its JSON text. Snapshot and pending approval live in the same per-thread JSON file as keys `browser_snapshot` and `pending_approval`.
- [ ] **Step 4:** Update callers of `append` to `append_message`; full check; PASS.
- [ ] **Step 5:** Commit `Store full tool-call history per local thread`.

### Task 4: Tool client and permission list

**Files:**
- Modify: `src/slackbot/local_llm_client.py`
- Create: `src/slackbot/local_tool_policy.py`
- Modify: `src/slackbot/config.py` (`tool_policy_path: str`, env `LOCAL_LLM_TOOL_POLICY`, default `$XDG_CONFIG_HOME/claude-slack-bot/local-llm-tools.json`)
- Test: `tests/test_local_llm_client.py`, `tests/test_local_tool_policy.py`

**Interfaces:**
- Consumes: `StreamAccumulator`, `ToolCall` (Task 2).
- Produces:
  - `LocalLlamaClient.list_tools() -> list[dict[str, Any]]` (the `definition` of each `GET /tools` entry)
  - `LocalLlamaClient.stream_turn(messages: list[dict[str, Any]], tools: list[dict[str, Any]], on_text: Callable[[str], Awaitable[None]]) -> StreamAccumulator`
  - `LocalLlamaClient.run_tool(call: ToolCall) -> tuple[str, bool]` (text, is_error). Invalid JSON arguments → `("invalid arguments: <error>", True)` without any HTTP call. `{"error": ...}` → `(error, True)`; `{"plain_text_response": ...}` → `(text, False)`.
  - `ToolPolicy.load(path: Path) -> ToolPolicy`; `ToolPolicy.needs_approval(name: str) -> bool`. File format `{"auto_allow": [..names..]}`. Missing file → written with the default list from Global Constraints, then loaded. Invalid file → `RuntimeError` naming the path.

- [ ] **Step 1:** Tests (aiohttp test server for HTTP): `test_list_tools_returns_definitions`; `test_stream_turn_sends_tools_and_collects_calls`; `test_run_tool_plain_text`; `test_run_tool_error_is_error`; `test_run_tool_invalid_json_makes_no_request`; `test_policy_defaults_written_when_missing`; `test_unknown_tool_needs_approval`; `test_ask_tools_need_approval` (each of `wsl_exec_ask`, `windows_exec_ask`, `wsl_sudo_ask`, `toolbox_install`); `test_invalid_policy_file_names_path`.
- [ ] **Step 2:** Run; FAIL.
- [ ] **Step 3:** Implement. `POST /tools` body `{"tool": name, "params": <parsed args>}` with `Authorization: Bearer <key>`.
- [ ] **Step 4:** Full check; PASS.
- [ ] **Step 5:** Commit `Add llama.cpp tool client and tool permission list`.

### Task 5: Matrix tool loop with approvals

**Files:**
- Modify: `src/slackbot/local_chat.py`
- Create: `src/slackbot/local_tool_messages.py` (Matrix text for tool lines, results, approval requests)
- Test: `tests/test_local_chat.py`, `tests/test_local_tool_messages.py`

**Interfaces:**
- Consumes: Tasks 2–4.
- Produces:
  - `LocalChatManager(client, store, matrix, policy: ToolPolicy, approver: str | None, edit_interval_seconds=0.75)`
  - `reply(room_id, thread_root, text, sender: str) -> None` and `reply_background(room_id, thread_root, text, sender: str) -> None`
  - `cancel_activity(room_id, thread_root, reason: str) -> None` (cancels pending approval and stops a running loop after the call in flight; used by Task 6)
  - `cancel_stale_approvals() -> None` (startup: every persisted pending approval is cleared and the thread gets `🔐 approval cancelled (bot restarted); nothing was run`)
  - Messages: `tool_line(call: ToolCall) -> str` (`🔧 <name> · <command or compact args>`), `tool_result(text: str, is_error: bool) -> str` (code block, 3,500-char cap with `… [N chars cut]`), `approval_request(call: ToolCall) -> str` (starts `🔐`, shows tool, full arguments, `cwd` when present, ends `reply y to run, n to refuse`).

`delete(room_id, thread_root)` also cancels any running loop and pending approval for that thread.

Behaviour (from spec §4): per-conversation `asyncio.Lock`; waiting for approval holds only that thread's state, never the lock that a reply needs (the approval answer is routed by `reply` checking `pending_approval` **before** taking the lock). Sender ≠ approver → the reply is logged and ignored for approval purposes (still treated as a normal message only if no approval is pending). New user text while a loop runs (no approval pending) → `cancel_activity` then a new turn.

- [ ] **Step 1:** Tests with fake client/matrix: `test_auto_tool_runs_and_result_goes_back`; `test_ask_tool_waits_for_y`; `test_no_post_tools_without_y` (assert fake `run_tool` never called before `y`); `test_n_declines_and_stops_round` (3 calls: auto, ask, auto; answer `n` → first ran, second and third get `not run: Robin stopped this round`); `test_other_text_declines_then_becomes_message`; `test_non_approver_cannot_approve`; `test_round_limit_40`; `test_restart_cancels_pending` (persist pending, new manager, `cancel_stale_approvals`, then `y` → nothing runs); `test_other_threads_not_blocked_while_waiting`; `test_delete_cancels_pending` (`delete()` during a pending approval → a later `y` runs nothing); `test_tool_result_truncated_in_matrix_full_in_store` (store copy capped by `store_tool_result`).
- [ ] **Step 2:** Run; FAIL.
- [ ] **Step 3:** Implement. Each round: `stream_turn` (edit the answer message as text arrives) → append `assistant_message()` → for each call: policy check → run or ask → append `{"role":"tool","tool_call_id":..,"content": store_tool_result(text)}` → loop while the turn had tool calls and rounds < 40.
- [ ] **Step 4:** Full check; PASS.
- [ ] **Step 5:** Commit `Run llama.cpp tools from Matrix replies with approvals`.

### Task 6: Mirror browser turns including tool calls

**Files:**
- Modify: `src/slackbot/local_llm_proxy.py`
- Create: `src/slackbot/local_history_diff.py`
- Modify: `src/slackbot/local_chat.py` (`start_web_mirror` / `update_web_mirror` / `finish_web_mirror` work on full messages)
- Test: `tests/test_local_history_diff.py`, `tests/test_local_llm_proxy.py`

**Interfaces:**
- Consumes: `StreamAccumulator` (Task 2); store snapshot API (Task 3); `cancel_activity` (Task 5); message helpers (Task 5).
- Produces:
  - `normalize_message(message: dict[str, Any]) -> dict[str, Any]` (role; content as stripped text from string or text parts; tool calls as `(id, name, arguments)`; tool results as `(tool_call_id, text)`; ignores `reasoning_content`, images, extra keys)
  - `@dataclass(frozen=True) class HistoryDiff: diverged: bool; new_messages: list[dict[str, Any]]`
  - `diff_history(snapshot: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> HistoryDiff` (compares normalized messages; `new_messages` = incoming from the first differing index; `diverged` when that index is inside the snapshot)

Proxy behaviour: for a mirrored request, find/create the thread by `X-Conversation-Id`, call `cancel_activity(..., "continued in the browser")`, diff against the browser snapshot, post `↩️ changed in the browser` if diverged, then post each new message (user prompt under Robin's identity; assistant tool calls via `tool_line`; tool results via `tool_result`), stream the answer, and save snapshot = incoming + the streamed `assistant_message()`; also replace the stored history with that snapshot.

- [ ] **Step 1:** Tests: `test_extension_posts_only_tail`; `test_tool_round_does_not_repost_prompt` (request 1: user; request 2: user + assistant(tool_calls) + tool → only the tool result is new, because the streamed assistant turn was already added to the snapshot); `test_parts_and_reasoning_equal_to_plain` (Review Focus 1); `test_regenerate_marks_divergence`; `test_edited_earlier_message_marks_divergence`; proxy test `test_browser_request_cancels_matrix_activity`; proxy test `test_non_browser_request_not_mirrored` (existing rule kept).
- [ ] **Step 2:** Run; FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Full check; PASS.
- [ ] **Step 5:** Commit `Mirror browser tool calls into the Matrix thread`.

### Task 7: Wiring, Windows host address, docs

**Files:**
- Modify: `src/slackbot/__main__.py` (pass `event.sender` into `handle_thread_reply` → `reply_background`; build `ToolPolicy`; `approver=cfg.matrix_user_user_id`; call `cancel_stale_approvals()` at startup)
- Modify: `src/slackbot/config.py` (`resolve_windows_host(url: str, route_file: Path = Path("/proc/net/route")) -> str`: replaces the host `windows-host` in `LOCAL_LLM_BASE_URL` with the WSL default gateway)
- Modify: `src/slackbot/matrix_commands.py` (help text: tool approvals `y`/`n`)
- Modify: `README.md` (local chat section: topology, tools, approvals, permission file, env vars `LOCAL_LLM_BASE_URL=http://windows-host:8081/v1`, `LLAMA_API_KEY`, `LOCAL_LLM_TOOL_POLICY`)
- Test: `tests/test_config.py` (or existing config tests), `tests/test_main*.py` if present

**Interfaces:**
- Consumes: everything above.

- [ ] **Step 1:** Tests: `test_windows_host_replaced_by_gateway` (sample `/proc/net/route` with gateway `01A012AC` → `172.18.160.1`); `test_other_hosts_unchanged`; `test_missing_default_route_raises` (clear message); `test_local_chat_requires_approver` (local LLM enabled but `MATRIX_USER_USER_ID` unset → startup `RuntimeError` saying approvals need Robin's Matrix user); a routing test that a thread reply passes the sender through.
- [ ] **Step 2:** Run; FAIL.
- [ ] **Step 3:** Implement and update docs.
- [ ] **Step 4:** Full check; PASS.
- [ ] **Step 5:** Commit `Wire local LLM tools into the bot and document setup`.

### Task 8: Windows network switch and end-to-end verification

**Files (Windows source in `H:\llm`, not this repo):**
- Modify: `H:\llm\start-llm.cmd` (`--host 0.0.0.0 --port 8081`; keep CRLF line endings)
- Create: `H:\llm\route-8080-to-bot.ps1` (elevated, idempotent): portproxy `0.0.0.0:8080 → 127.0.0.1:9321`; firewall rule "llama-server 8081 (WSL only)" inbound TCP 8081 with `RemoteAddress 172.16.0.0/12`; leaves rule "llama-server 8080" for the portproxy listener
- Modify: `H:\llm\README.md` (topology, how to undo: `netsh interface portproxy delete v4tov4 listenport=8080 listenaddress=0.0.0.0`)
- Bot env file: `LOCAL_LLM_BASE_URL=http://windows-host:8081/v1`, `LLAMA_API_KEY` (from `C:\ProgramData\llm\api-key.txt`)

- [ ] **Step 1:** Robin runs the deploy (`C:\ProgramData\llm\deploy-protected.ps1`, reviews the diff, `y`) and `route-8080-to-bot.ps1` elevated; restart llama-server from a normal session and restart `claude-slack-bot.service`.
- [ ] **Step 2:** Verify reachability: `curl --compressed` returns 200 for `/` and `/health` on port 8080 from WSL, LAN (`10.0.30.10`) and Tailscale (`monster-desktop-1.tailcc7d.ts.net`); port 8081 refuses from another tailnet device (or LAN host); WSL reaches `windows-host:8081/health`.
- [ ] **Step 3:** Browser test: new chat with a sandbox tool call (`run whoami in the sandbox`) → Matrix thread shows prompt once, `🔧 exec_shell_command · whoami`, result `root`, answer.
- [ ] **Step 4:** Matrix test: reply in that thread `check disk space in WSL with wsl_exec_ask` → `🔐` request; `n` → model told it was declined; repeat and `y` → runs. A sandbox command from Matrix runs without asking.
- [ ] **Step 5:** Restart the bot with an approval pending → thread shows the cancellation; a late `y` runs nothing (check `/var/log/llm-hatch/hatch.log` has no new entry).
- [ ] **Step 6:** Update both READMEs' Claude Sessions tables; commit README changes in each repo.
