import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import pytest

from slackbot.local_chat import LocalChatManager
from slackbot.local_chat_store import LocalChatStore, store_tool_result
from slackbot.local_llm_stream import StreamAccumulator, ToolCall
from slackbot.local_tool_policy import DEFAULT_AUTO_ALLOW, ToolPolicy

ROBIN = "@robin:example.org"
STOPPED = "not run: Robin stopped this round"
WAIT_SECONDS = 2


def _auto(call_id: str, path: str = "/etc/hosts") -> ToolCall:
    return ToolCall(call_id, "read_file", json.dumps({"path": path}))


def _ask(call_id: str, command: str = "apt-get update") -> ToolCall:
    return ToolCall(call_id, "wsl_sudo_ask", json.dumps({"command": command}))


@dataclass
class Turn:
    content: str = ""
    calls: list[ToolCall] = field(default_factory=list)


def _accumulator(turn: Turn) -> StreamAccumulator:
    accumulator = StreamAccumulator()
    deltas: list[dict[str, Any]] = []
    if turn.content:
        deltas.append({"content": turn.content})
    for index, call in enumerate(turn.calls):
        function = {"name": call.name, "arguments": call.arguments}
        deltas.append({"tool_calls": [{"index": index, "id": call.id, "function": function}]})
    for delta in deltas:
        accumulator.feed(f"data: {json.dumps({'choices': [{'delta': delta}]})}\n\n")
    return accumulator


@dataclass
class FakeLlama:
    turns: list[Turn] = field(default_factory=list)
    default_turn: Turn = field(default_factory=lambda: Turn("Hello there"))
    requests: list[list[dict[str, Any]]] = field(default_factory=list)
    ran: list[ToolCall] = field(default_factory=list)
    tool_output: str = "tool output"
    tool_error: Exception | None = None
    tool_gate: asyncio.Event | None = None
    tool_started: asyncio.Event = field(default_factory=asyncio.Event)

    async def list_tools(self) -> list[dict[str, Any]]:
        return [{"type": "function", "function": {"name": "read_file"}}]

    async def stream_turn(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], Awaitable[None]],
    ) -> StreamAccumulator:
        assert tools
        self.requests.append(json.loads(json.dumps(messages)))
        turn = self.turns.pop(0) if self.turns else self.default_turn
        if turn.content:
            await on_text(turn.content)
        return _accumulator(turn)

    async def run_tool(self, call: ToolCall) -> tuple[str, bool]:
        self.ran.append(call)
        self.tool_started.set()
        if self.tool_gate is not None:
            await self.tool_gate.wait()
        if self.tool_error is not None:
            raise self.tool_error
        return self.tool_output, False


@dataclass
class FakeMatrix:
    posts: list[tuple[str, str, str]] = field(default_factory=list)
    edits: list[tuple[str, str, str]] = field(default_factory=list)
    user_posts: list[str] = field(default_factory=list)
    top_level_user_flags: list[bool] = field(default_factory=list)
    changed: asyncio.Condition = field(default_factory=asyncio.Condition)

    async def post_top_level(
        self,
        text: str,
        room_id: str | None = None,
        as_user: bool = False,
    ) -> str:
        event_id = f"$root-{len(self.posts)}"
        self.posts.append((event_id, text, room_id or ""))
        self.top_level_user_flags.append(as_user)
        return event_id

    async def post_in_thread(
        self,
        thread_root: str,
        text: str,
        room_id: str | None = None,
        as_user: bool = False,
    ) -> str:
        event_id = f"$reply-{len(self.posts)}"
        self.posts.append((thread_root, text, room_id or ""))
        if as_user:
            self.user_posts.append(text)
        async with self.changed:
            self.changed.notify_all()
        return event_id

    async def edit_top_level(self, ts: str, text: str, room_id: str | None = None) -> None:
        self.edits.append((ts, text, room_id or ""))

    def texts(self, thread_root: str = "$root") -> list[str]:
        return [text for root, text, _ in self.posts if root == thread_root]

    async def wait_post(self, prefix: str, thread_root: str = "$root") -> None:
        def seen() -> bool:
            return any(text.startswith(prefix) for text in self.texts(thread_root))

        async with asyncio.timeout(WAIT_SECONDS), self.changed:
            await self.changed.wait_for(seen)


def _manager(tmp_path, llama=None, approver: str | None = ROBIN):
    llama = llama or FakeLlama()
    matrix = FakeMatrix()
    store = LocalChatStore(str(tmp_path))
    manager = LocalChatManager(
        client=llama,
        store=store,
        matrix=matrix,
        policy=ToolPolicy(frozenset(DEFAULT_AUTO_ALLOW)),
        approver=approver,
        edit_interval_seconds=0,
    )
    return manager, llama, matrix, store


def _tool_messages(store: LocalChatStore, thread_root: str = "$root") -> dict[str, str]:
    messages = store.load("!room", thread_root).messages
    return {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}


def _assert_every_call_answered_once(store: LocalChatStore, thread_root: str = "$root") -> None:
    messages = store.load("!room", thread_root).messages
    call_ids = [
        call["id"]
        for message in messages
        if message["role"] == "assistant"
        for call in message.get("tool_calls", [])
    ]
    result_ids = [m["tool_call_id"] for m in messages if m["role"] == "tool"]
    assert sorted(call_ids) == sorted(result_ids)
    assert len(set(result_ids)) == len(result_ids)


async def _finish(task: asyncio.Task[None]) -> None:
    async with asyncio.timeout(WAIT_SECONDS):
        await task


@pytest.mark.asyncio
async def test_start_streams_answer_and_persists_history(tmp_path) -> None:
    manager, llama, matrix, store = _manager(tmp_path)

    await manager.start("!room", "$root", "Say hello")

    assert manager.is_conversation("!room", "$root") is True
    assert matrix.posts == [("$root", "…", "!room")]
    assert matrix.edits[-1][1] == "Hello there"
    conversation = store.load("!room", "$root")
    assert conversation.messages == [
        {"role": "user", "content": "Say hello"},
        {"role": "assistant", "content": "Hello there"},
    ]
    assert llama.requests[0] == [{"role": "user", "content": "Say hello"}]


@pytest.mark.asyncio
async def test_reply_sends_existing_history_to_model(tmp_path) -> None:
    manager, llama, _, _ = _manager(tmp_path)
    await manager.start("!room", "$root", "First")

    await manager.reply("!room", "$root", "Second", ROBIN)

    sent = llama.requests[-1]
    assert [message["content"] for message in sent] == [
        "First",
        "Hello there",
        "Second",
    ]


@pytest.mark.asyncio
async def test_auto_tool_runs_and_result_goes_back(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("Looking.", [_auto("c1")])], tool_output="127.0.0.1 localhost")
    manager, _, matrix, store = _manager(tmp_path, llama)

    await manager.start("!room", "$root", "Read hosts")

    assert llama.ran == [_auto("c1")]
    assert len(llama.requests) == 2
    assert llama.requests[1][-2]["tool_calls"][0]["id"] == "c1"
    assert llama.requests[1][-1] == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": "127.0.0.1 localhost",
    }
    assert '🔧 read_file · {"path":"/etc/hosts"}' in matrix.texts()
    assert "```\n127.0.0.1 localhost\n```" in matrix.texts()
    assert store.load("!room", "$root").messages[-1] == {
        "role": "assistant",
        "content": "Hello there",
    }
    _assert_every_call_answered_once(store)


@pytest.mark.asyncio
async def test_ask_tool_waits_for_y(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [_ask("c1")])])
    manager, _, matrix, store = _manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Update", ROBIN))
    await matrix.wait_post("🔐")
    pending = store.pending_approval("!room", "$root")
    assert pending is not None
    assert pending["tool_call_id"] == "c1"
    assert pending["name"] == "wsl_sudo_ask"
    assert pending["arguments"] == _ask("c1").arguments
    assert llama.ran == []

    await manager.reply("!room", "$root", " Yes ", ROBIN)
    await _finish(task)

    assert llama.ran == [_ask("c1")]
    assert _tool_messages(store) == {"c1": "tool output"}
    assert store.pending_approval("!room", "$root") is None
    _assert_every_call_answered_once(store)


@pytest.mark.asyncio
async def test_no_post_tools_without_y(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [_ask("c1")])])
    manager, _, matrix, store = _manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Update", ROBIN))
    await matrix.wait_post("🔐")
    for _ in range(20):
        await asyncio.sleep(0)
    assert llama.ran == []

    await manager.reply("!room", "$root", "N", ROBIN)
    await _finish(task)

    assert llama.ran == []
    assert _tool_messages(store) == {"c1": STOPPED}


@pytest.mark.asyncio
async def test_n_declines_and_stops_round(tmp_path) -> None:
    calls = [_auto("c1"), _ask("c2"), _auto("c3", "/etc/passwd")]
    llama = FakeLlama(turns=[Turn("", calls)])
    manager, _, matrix, store = _manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐")
    await manager.reply("!room", "$root", "n", ROBIN)
    await _finish(task)

    assert llama.ran == [_auto("c1")]
    assert _tool_messages(store) == {"c1": "tool output", "c2": STOPPED, "c3": STOPPED}
    assert len(llama.requests) == 2
    assert llama.requests[1][-1] == {"role": "tool", "tool_call_id": "c3", "content": STOPPED}
    assert f"🚫 wsl_sudo_ask · {STOPPED}" in matrix.texts()
    _assert_every_call_answered_once(store)


@pytest.mark.asyncio
async def test_other_text_declines_then_becomes_message(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [_ask("c1"), _auto("c2")])])
    manager, _, matrix, store = _manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐")
    await manager.reply("!room", "$root", "no, use the sandbox instead", ROBIN)
    await _finish(task)

    assert llama.ran == []
    assert len(llama.requests) == 2
    assert [m["role"] for m in llama.requests[1]] == ["user", "assistant", "tool", "tool", "user"]
    assert llama.requests[1][-1]["content"] == "no, use the sandbox instead"
    assert _tool_messages(store) == {"c1": STOPPED, "c2": STOPPED}
    _assert_every_call_answered_once(store)


@pytest.mark.asyncio
async def test_non_approver_cannot_approve(tmp_path, caplog) -> None:
    llama = FakeLlama(turns=[Turn("", [_ask("c1")])])
    manager, _, matrix, store = _manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐")
    posts_before = len(matrix.posts)
    await manager.reply("!room", "$root", "y", "@mallory:example.org")
    await manager.reply("!room", "$root", "run it anyway", "@mallory:example.org")

    assert llama.ran == []
    assert len(matrix.posts) == posts_before
    assert len(llama.requests) == 1
    assert store.pending_approval("!room", "$root") is not None
    assert "@mallory:example.org" in caplog.text

    await manager.reply("!room", "$root", "n", ROBIN)
    await _finish(task)
    assert llama.ran == []


@pytest.mark.asyncio
async def test_round_limit_40(tmp_path) -> None:
    llama = FakeLlama(default_turn=Turn("", [_auto("again")]))
    manager, _, matrix, store = _manager(tmp_path, llama)

    await manager.start("!room", "$root", "Loop forever")

    assert len(llama.ran) == 40
    assert len(llama.requests) == 40
    assert matrix.texts()[-1] == "⚠️ stopped after 40 tool rounds"
    assert len(_tool_messages(store)) == 1  # every round reuses the id "again"
    messages = store.load("!room", "$root").messages
    assert sum(1 for m in messages if m["role"] == "tool") == 40


@pytest.mark.asyncio
async def test_restart_cancels_pending(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [_ask("c1")])])
    manager, _, matrix, store = _manager(tmp_path, llama)
    store.create("!room", "$root")
    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐")
    task.cancel()  # the bot process goes away while waiting
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert store.pending_approval("!room", "$root") is not None

    restarted, llama2, matrix2, store2 = _manager(tmp_path)
    await restarted.cancel_stale_approvals()

    assert matrix2.texts() == ["🔐 approval cancelled (bot restarted); nothing was run"]
    assert store2.pending_approval("!room", "$root") is None

    await restarted.reply("!room", "$root", "y", ROBIN)

    assert llama.ran == []
    assert llama2.ran == []


@pytest.mark.asyncio
async def test_late_y_after_restart_without_cleanup_runs_nothing(tmp_path) -> None:
    store = LocalChatStore(str(tmp_path))
    store.create("!room", "$root")
    store.save_pending_approval(
        "!room",
        "$root",
        {"tool_call_id": "c1", "name": "wsl_sudo_ask", "arguments": "{}"},
    )
    manager, llama, matrix, _ = _manager(tmp_path)

    await manager.reply("!room", "$root", "y", ROBIN)

    assert llama.ran == []
    assert llama.requests == []
    assert matrix.texts() == ["🔐 approval cancelled (bot restarted); nothing was run"]
    assert store.pending_approval("!room", "$root") is None

    await manager.reply("!room", "$root", "y", ROBIN)

    assert llama.ran == []
    assert len(llama.requests) == 1  # now just a normal message


@pytest.mark.asyncio
async def test_other_text_after_restart_becomes_message(tmp_path) -> None:
    store = LocalChatStore(str(tmp_path))
    store.create("!room", "$root")
    store.save_pending_approval("!room", "$root", {"tool_call_id": "c1", "name": "x"})
    manager, llama, matrix, _ = _manager(tmp_path)

    await manager.reply("!room", "$root", "What happened?", ROBIN)

    assert matrix.texts()[0] == "🔐 approval cancelled (bot restarted); nothing was run"
    assert llama.requests[0][-1] == {"role": "user", "content": "What happened?"}


@pytest.mark.asyncio
async def test_other_threads_not_blocked_while_waiting(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [_ask("c1")])])
    manager, _, matrix, store = _manager(tmp_path, llama)
    store.create("!room", "$root")
    store.create("!room", "$other")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐")
    async with asyncio.timeout(WAIT_SECONDS):
        await manager.reply("!room", "$other", "Hi", ROBIN)

    assert store.load("!room", "$other").messages[-1]["content"] == "Hello there"
    assert not task.done()

    await manager.reply("!room", "$root", "n", ROBIN)
    await _finish(task)


@pytest.mark.asyncio
async def test_delete_cancels_pending(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [_ask("c1")])])
    manager, _, matrix, store = _manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐")
    posts_before = len(matrix.posts)
    manager.delete("!room", "$root")
    await _finish(task)

    assert manager.is_conversation("!room", "$root") is False
    assert store.pending_approvals() == []
    assert len(matrix.posts) == posts_before
    assert llama.ran == []
    assert len(llama.requests) == 1


@pytest.mark.asyncio
async def test_cancel_activity_cancels_pending_and_remaining_calls(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [_auto("c1"), _ask("c2"), _auto("c3")])])
    manager, _, matrix, store = _manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐")
    manager.cancel_activity("!room", "$root", "browser continued")
    await _finish(task)

    cancelled = "not run: cancelled (browser continued)"
    assert llama.ran == [_auto("c1")]
    assert _tool_messages(store) == {"c1": "tool output", "c2": cancelled, "c3": cancelled}
    assert "🔐 approval cancelled (browser continued); nothing was run" in matrix.texts()
    assert store.pending_approval("!room", "$root") is None
    assert len(llama.requests) == 1
    _assert_every_call_answered_once(store)


@pytest.mark.asyncio
async def test_cancel_activity_clears_stale_pending(tmp_path) -> None:
    manager, llama, matrix, store = _manager(tmp_path)
    store.create("!room", "$root")
    store.save_pending_approval("!room", "$root", {"tool_call_id": "c1", "name": "x"})

    manager.cancel_activity("!room", "$root", "browser continued")
    await matrix.wait_post("🔐 approval cancelled (browser continued)")

    assert store.pending_approval("!room", "$root") is None
    await manager.shutdown()


@pytest.mark.asyncio
async def test_new_text_stops_running_loop_after_call_in_flight(tmp_path) -> None:
    gate = asyncio.Event()
    llama = FakeLlama(turns=[Turn("", [_auto("c1"), _auto("c2")])], tool_gate=gate)
    manager, _, _, store = _manager(tmp_path, llama)
    store.create("!room", "$root")

    first = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    async with asyncio.timeout(WAIT_SECONDS):
        await llama.tool_started.wait()
    second = asyncio.create_task(manager.reply("!room", "$root", "Stop that", ROBIN))
    await asyncio.sleep(0)
    gate.set()
    await _finish(first)
    await _finish(second)

    assert llama.ran == [_auto("c1")]
    assert _tool_messages(store) == {"c1": "tool output", "c2": "not run: cancelled (new message)"}
    assert len(llama.requests) == 2
    assert llama.requests[1][-1] == {"role": "user", "content": "Stop that"}
    _assert_every_call_answered_once(store)


@pytest.mark.asyncio
async def test_tool_error_is_shown_and_given_to_model(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [_auto("c1")])], tool_error=RuntimeError("bad reply"))
    manager, _, matrix, store = _manager(tmp_path, llama)

    await manager.start("!room", "$root", "Read")

    assert _tool_messages(store) == {"c1": "tool error: bad reply"}
    assert "❌ tool error\n```\ntool error: bad reply\n```" in matrix.texts()
    assert len(llama.requests) == 2


@pytest.mark.asyncio
async def test_no_approver_refuses_approval_tools(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [_ask("c1"), _auto("c2")])])
    manager, _, matrix, store = _manager(tmp_path, llama, approver=None)

    await manager.start("!room", "$root", "Go")

    refused = "not run: no approver configured"
    assert llama.ran == []
    assert _tool_messages(store) == {"c1": refused, "c2": refused}
    assert not any(text.startswith("🔐") for text in matrix.texts())
    assert store.pending_approval("!room", "$root") is None


@pytest.mark.asyncio
async def test_tool_result_truncated_in_matrix_full_in_store(tmp_path) -> None:
    output = "x" * 30_000
    llama = FakeLlama(turns=[Turn("", [_auto("c1")])], tool_output=output)
    manager, _, matrix, store = _manager(tmp_path, llama)

    await manager.start("!room", "$root", "Read")

    shown = next(text for text in matrix.texts() if text.startswith("```"))
    assert len(shown) < 3_600
    assert "… [26500 chars cut]" in shown
    assert _tool_messages(store) == {"c1": store_tool_result(output)}


@pytest.mark.asyncio
async def test_web_mirror_creates_continuable_matrix_thread(tmp_path) -> None:
    manager, _, matrix, store = _manager(tmp_path)
    history = [
        {"role": "user", "content": "Earlier question"},
        {"role": "assistant", "content": "Earlier answer"},
        {"role": "user", "content": "Browser prompt"},
    ]

    thread_root, response_event = await manager.start_web_mirror(
        "!room",
        "Browser prompt",
        history,
        "browser-conversation",
    )
    await manager.update_web_mirror("!room", response_event, "Browser")
    await manager.finish_web_mirror(
        "!room",
        thread_root,
        response_event,
        "Browser answer",
    )

    assert matrix.posts[0][1] == "🟢 Local: New Chat  ·  llama.cpp Web UI"
    assert matrix.top_level_user_flags == [False]
    assert matrix.posts[1] == (thread_root, "Browser prompt", "!room")
    assert matrix.user_posts == ["Browser prompt"]
    assert matrix.edits[0] == (
        thread_root,
        "🟢 Local: Earlier question  ·  llama.cpp Web UI",
        "!room",
    )
    assert manager.is_conversation("!room", thread_root) is True
    assert store.load("!room", thread_root).messages == [
        *history,
        {"role": "assistant", "content": "Browser answer"},
    ]

    next_history = [*history, {"role": "assistant", "content": "Browser answer"}]
    next_history.append({"role": "user", "content": "Follow-up"})
    reused_root, _ = await manager.start_web_mirror(
        "!room",
        "Follow-up",
        next_history,
        "browser-conversation",
    )

    assert reused_root == thread_root
    assert matrix.posts[-2] == (thread_root, "Follow-up", "!room")
    assert matrix.user_posts == ["Browser prompt", "Follow-up"]


def test_delete_removes_persisted_conversation(tmp_path) -> None:
    manager, _, _, store = _manager(tmp_path)
    store.create("!room", "$root")

    manager.delete("!room", "$root")

    assert manager.is_conversation("!room", "$root") is False
