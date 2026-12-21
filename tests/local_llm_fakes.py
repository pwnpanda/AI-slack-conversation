"""Fakes for the local-model client and Matrix used by local chat tests."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from slackbot.local_chat import LocalChatManager
from slackbot.local_chat_store import LocalChatStore
from slackbot.local_llm_stream import StreamAccumulator, ToolCall
from slackbot.local_tool_output import ToolOutputStore
from slackbot.local_tool_policy import DEFAULT_AUTO_ALLOW, ToolPolicy

ROBIN = "@robin:example.org"
STOPPED = "not run: Robin stopped this round"
WAIT_SECONDS = 2


def auto_call(call_id: str, path: str = "/etc/hosts") -> ToolCall:
    return ToolCall(call_id, "read_file", json.dumps({"path": path}))


def ask_call(call_id: str, command: str = "apt-get update") -> ToolCall:
    return ToolCall(call_id, "wsl_sudo_ask", json.dumps({"command": command}))


@dataclass
class Turn:
    content: str = ""
    calls: list[ToolCall] = field(default_factory=list)
    error: str | None = None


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
    if turn.error is not None:
        error = {"error": {"code": 500, "message": turn.error, "type": "server_error"}}
        accumulator.feed(f"data: {json.dumps(error)}\n\n")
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
    stream_gate: asyncio.Event | None = None
    stream_started: asyncio.Event = field(default_factory=asyncio.Event)
    stream_cancelled: bool = False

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
        self.stream_started.set()
        if self.stream_gate is not None:
            try:
                await self.stream_gate.wait()
            except asyncio.CancelledError:
                self.stream_cancelled = True
                raise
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

    async def wait_post(self, prefix: str, thread_root: str = "$root", count: int = 1) -> None:
        def seen() -> bool:
            matches = [text for text in self.texts(thread_root) if text.startswith(prefix)]
            return len(matches) >= count

        async with asyncio.timeout(WAIT_SECONDS), self.changed:
            await self.changed.wait_for(seen)


def make_manager(tmp_path, llama=None, approver: str = ROBIN):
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
        tool_outputs=ToolOutputStore(tmp_path / "tool-output"),
    )
    return manager, llama, matrix, store


def tool_messages(store: LocalChatStore, thread_root: str = "$root") -> dict[str, str]:
    messages = store.load("!room", thread_root).messages
    return {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}


def assert_every_call_answered_once(store: LocalChatStore, thread_root: str = "$root") -> None:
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


async def finish(task: asyncio.Task[None]) -> None:
    async with asyncio.timeout(WAIT_SECONDS):
        await task
