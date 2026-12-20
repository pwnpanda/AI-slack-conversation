"""Matrix conversation controller for the local llama.cpp model."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import aiohttp

from slackbot.events import top_level_text
from slackbot.local_chat_store import LocalChatStore, store_tool_result
from slackbot.local_llm_stream import StreamAccumulator, ToolCall
from slackbot.local_tool_messages import (
    approval_cancelled,
    approval_request,
    not_run,
    round_limit,
    tool_line,
    tool_result,
)
from slackbot.local_tool_policy import ToolPolicy

log = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 40
STOPPED_RESULT = "not run: Robin stopped this round"
NO_APPROVER_RESULT = "not run: no approver configured"
_YES = frozenset({"y", "yes"})
_NO = frozenset({"n", "no"})
_CLIENT_ERRORS = (RuntimeError, aiohttp.ClientError, TimeoutError)

type _Key = tuple[str, str]

_WEB_PLACEHOLDER_NAME = "New Chat"
_WEB_SOURCE = "llama.cpp Web UI"
_WEB_TITLE_MAX_CHARS = 120


def _web_title(history: list[dict[str, str]]) -> str:
    for message in history:
        if message["role"] != "user":
            continue
        for line in message["content"].splitlines():
            if line.strip():
                title = line.strip()
                if len(title) <= _WEB_TITLE_MAX_CHARS:
                    return title
                return title[: _WEB_TITLE_MAX_CHARS - 1] + "…"
    return ""


class _MatrixProto(Protocol):
    async def post_top_level(
        self,
        text: str,
        room_id: str | None = None,
        as_user: bool = False,
    ) -> str: ...

    async def post_in_thread(
        self,
        thread_root: str,
        text: str,
        room_id: str | None = None,
        as_user: bool = False,
    ) -> str: ...

    async def edit_top_level(self, ts: str, text: str, room_id: str | None = None) -> None: ...


class _LlamaProto(Protocol):
    async def list_tools(self) -> list[dict[str, Any]]: ...

    async def stream_turn(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], Awaitable[None]],
    ) -> StreamAccumulator: ...

    async def run_tool(self, call: ToolCall) -> tuple[str, bool]: ...


@dataclass(frozen=True)
class _Decision:
    """Robin's answer to one approval request, or its cancellation."""

    kind: Literal["run", "refuse", "other", "cancel"]
    reason: str = ""


@dataclass
class _Run:
    """A tool loop in progress for one conversation."""

    cancel_reason: str | None = None


@dataclass(frozen=True)
class _CallOutcome:
    result: str
    stop: str | None = None
    end_loop: bool = False


class LocalChatManager:
    """Stream local-model answers into Matrix and run the model's tool calls.

    Tools outside the policy's auto-allow list run only after the approver answers
    ``y``/``yes`` in the thread while this process is waiting for that exact call.
    """

    def __init__(
        self,
        client: _LlamaProto,
        store: LocalChatStore,
        matrix: _MatrixProto,
        policy: ToolPolicy,
        approver: str | None,
        edit_interval_seconds: float = 0.75,
    ) -> None:
        self._client = client
        self._store = store
        self._matrix = matrix
        self._policy = policy
        self._approver = approver
        self._edit_interval_seconds = edit_interval_seconds
        self._locks: dict[_Key, asyncio.Lock] = {}
        self._runs: dict[_Key, _Run] = {}
        self._waiters: dict[_Key, asyncio.Future[_Decision]] = {}
        self._response_tasks: set[asyncio.Task[None]] = set()

    def is_conversation(self, room_id: str, thread_root: str) -> bool:
        return self._store.exists(room_id, thread_root)

    async def start(self, room_id: str, thread_root: str, prompt: str) -> None:
        self._store.create(room_id, thread_root)
        await self._new_turn((room_id, thread_root), prompt)

    def start_background(self, room_id: str, thread_root: str, prompt: str) -> None:
        self._spawn_response(self.start(room_id, thread_root, prompt))

    async def reply(self, room_id: str, thread_root: str, text: str, sender: str) -> None:
        """Handle a Matrix message in a local thread.

        While an approval is pending the message answers it (approver only): ``y``/``yes``
        runs the call, ``n``/``no`` refuses, other text refuses and then starts a new turn.
        Otherwise the message cancels any running loop and starts a new turn.
        """
        key = (room_id, thread_root)
        if key in self._waiters:
            if not self._answer_live_approval(key, text, sender):
                return
        elif self._has_stale_approval(key):
            if not await self._answer_stale_approval(key, text, sender):
                return
        elif key in self._runs:
            self._cancel(key, "new message")
        await self._new_turn(key, text)

    def reply_background(self, room_id: str, thread_root: str, text: str, sender: str) -> None:
        self._spawn_response(self.reply(room_id, thread_root, text, sender))

    def cancel_activity(self, room_id: str, thread_root: str, reason: str) -> None:
        """Cancel a pending approval and stop a running loop after the call in flight."""
        key = (room_id, thread_root)
        if self._cancel(key, reason):
            self._spawn_response(self._post(key, approval_cancelled(reason)))

    async def cancel_stale_approvals(self) -> None:
        """Cancel every persisted approval left over from a previous bot process."""
        for room_id, thread_root, pending in self._store.pending_approvals():
            key = (room_id, thread_root)
            if key in self._waiters:
                continue
            log.info("cancelling stale approval in %s/%s: %s", room_id, thread_root, pending)
            self._store.clear_pending_approval(room_id, thread_root)
            await self._post(key, approval_cancelled("bot restarted"))

    async def start_web_mirror(
        self,
        room_id: str,
        prompt: str,
        history: list[dict[str, str]],
        conversation_id: str | None,
    ) -> tuple[str, str]:
        target = self._store.web_thread(conversation_id) if conversation_id else None
        if target is not None and target[0] == room_id:
            thread_root = target[1]
        else:
            thread_root = await self._matrix.post_top_level(
                top_level_text(
                    _WEB_PLACEHOLDER_NAME,
                    _WEB_SOURCE,
                    "active",
                    "local",
                ),
                room_id=room_id,
            )
            if conversation_id:
                self._store.save_web_thread(conversation_id, room_id, thread_root)
        title = _web_title(history)
        if title:
            await self._matrix.edit_top_level(
                thread_root,
                top_level_text(title, _WEB_SOURCE, "active", "local"),
                room_id=room_id,
            )
        await self._matrix.post_in_thread(
            thread_root,
            prompt,
            room_id=room_id,
            as_user=True,
        )
        self._store.replace_messages(room_id, thread_root, history)
        response_event = await self._matrix.post_in_thread(
            thread_root,
            "…",
            room_id=room_id,
        )
        return thread_root, response_event

    async def update_web_mirror(
        self,
        room_id: str,
        response_event: str,
        answer: str,
    ) -> None:
        await self._matrix.edit_top_level(response_event, answer, room_id=room_id)

    async def finish_web_mirror(
        self,
        room_id: str,
        thread_root: str,
        response_event: str,
        answer: str,
    ) -> None:
        answer = answer.strip() or "❌ Local model returned an empty response."
        await self.update_web_mirror(room_id, response_event, answer)
        self._store.append_message(room_id, thread_root, {"role": "assistant", "content": answer})

    async def shutdown(self) -> None:
        for task in self._response_tasks:
            task.cancel()
        if self._response_tasks:
            await asyncio.gather(*self._response_tasks, return_exceptions=True)

    def delete(self, room_id: str, thread_root: str) -> None:
        self._cancel((room_id, thread_root), "thread deleted")
        self._store.delete(room_id, thread_root)

    def _spawn_response(self, coroutine: Coroutine[Any, Any, object]) -> None:
        task = asyncio.create_task(self._run_response(coroutine))
        self._response_tasks.add(task)
        task.add_done_callback(self._response_tasks.discard)

    @staticmethod
    async def _run_response(coroutine: Coroutine[Any, Any, object]) -> None:
        try:
            await coroutine
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("background local-model response failed")

    def _answer_live_approval(self, key: _Key, text: str, sender: str) -> bool:
        """Resolve the waiting approval; return True when the text is also a new message."""
        if sender != self._approver:
            log.warning("ignoring approval answer from %s in %s (not the approver)", sender, key)
            return False
        answer = text.strip().lower()
        if answer in _YES:
            self._resolve(key, _Decision("run"))
            return False
        if answer in _NO:
            self._resolve(key, _Decision("refuse"))
            return False
        self._resolve(key, _Decision("other"))
        return True

    def _has_stale_approval(self, key: _Key) -> bool:
        return self._store.exists(*key) and self._store.pending_approval(*key) is not None

    async def _answer_stale_approval(self, key: _Key, text: str, sender: str) -> bool:
        """Cancel an approval nobody waits for; return True when the text is a new message."""
        if sender != self._approver:
            log.warning("ignoring reply from %s in %s: stale approval pending", sender, key)
            return False
        self._store.clear_pending_approval(*key)
        await self._post(key, approval_cancelled("bot restarted"))
        return text.strip().lower() not in _YES | _NO

    def _cancel(self, key: _Key, reason: str) -> bool:
        """Stop the loop and any approval; return True if only a stale approval was cleared."""
        run = self._runs.get(key)
        if run is not None and run.cancel_reason is None:
            run.cancel_reason = reason
        if key in self._waiters:
            self._resolve(key, _Decision("cancel", reason))
            return False
        if self._has_stale_approval(key):
            self._store.clear_pending_approval(*key)
            return True
        return False

    def _resolve(self, key: _Key, decision: _Decision) -> None:
        waiter = self._waiters.pop(key)
        if self._store.exists(*key):
            self._store.clear_pending_approval(*key)
        if not waiter.done():
            waiter.set_result(decision)

    async def _post(self, key: _Key, text: str) -> str | None:
        room_id, thread_root = key
        if not self._store.exists(room_id, thread_root):
            log.info("not posting to deleted local thread %s", key)
            return None
        return await self._matrix.post_in_thread(thread_root, text, room_id=room_id)

    async def _new_turn(self, key: _Key, text: str) -> None:
        async with self._locks.setdefault(key, asyncio.Lock()):
            if not self._store.exists(*key):
                log.info("local thread %s was deleted; dropping message", key)
                return
            self._store.append_message(*key, {"role": "user", "content": text})
            run = _Run()
            self._runs[key] = run
            try:
                await self._tool_loop(key, run)
            finally:
                del self._runs[key]

    async def _tool_loop(self, key: _Key, run: _Run) -> None:
        try:
            tools = await self._client.list_tools()
        except _CLIENT_ERRORS as exc:
            log.warning("listing local tools failed: %s", exc)
            await self._post(key, f"❌ Local model request failed: {exc}")
            return
        for _ in range(MAX_TOOL_ROUNDS):
            if run.cancel_reason is not None:
                return
            calls = await self._model_turn(key, tools)
            if not calls:
                return
            if not await self._tool_round(key, run, calls):
                return
        await self._post(key, round_limit(MAX_TOOL_ROUNDS))

    async def _model_turn(self, key: _Key, tools: list[dict[str, Any]]) -> list[ToolCall]:
        """Stream one model answer into a new message; return the tool calls it made."""
        room_id, thread_root = key
        event_id = await self._matrix.post_in_thread(thread_root, "…", room_id=room_id)
        answer = ""
        last_edit = asyncio.get_running_loop().time()

        async def on_text(chunk: str) -> None:
            nonlocal answer, last_edit
            answer += chunk
            now = asyncio.get_running_loop().time()
            if now - last_edit >= self._edit_interval_seconds:
                await self._matrix.edit_top_level(event_id, answer, room_id=room_id)
                last_edit = now

        try:
            turn = await self._client.stream_turn(self._store.recent_messages(*key), tools, on_text)
        except Exception as exc:
            log.exception("local model response failed")
            text = f"❌ Local model request failed: {exc}"
            await self._matrix.edit_top_level(event_id, text, room_id=room_id)
            return []
        if not self._store.exists(*key):
            return []
        self._store.append_message(*key, turn.assistant_message())
        await self._matrix.edit_top_level(event_id, _shown_answer(turn), room_id=room_id)
        return turn.tool_calls

    async def _tool_round(self, key: _Key, run: _Run, calls: list[ToolCall]) -> bool:
        """Answer every call of one round; return True when the model should go on."""
        stop: str | None = None
        end_loop = False
        for call in calls:
            if stop is None and run.cancel_reason is not None:
                stop, end_loop = _cancelled_result(run.cancel_reason), True
            if stop is not None:
                result = stop
            else:
                outcome = await self._handle_call(key, call)
                result, stop = outcome.result, outcome.stop
                end_loop = end_loop or outcome.end_loop
            if not self._store.exists(*key):
                return False
            message = {
                "role": "tool",
                "tool_call_id": call.id,
                "content": store_tool_result(result),
            }
            self._store.append_message(*key, message)
        return not end_loop and run.cancel_reason is None

    async def _handle_call(self, key: _Key, call: ToolCall) -> _CallOutcome:
        if not self._policy.needs_approval(call.name):
            return _CallOutcome(await self._run_and_show(key, call))
        if self._approver is None:
            await self._post(key, not_run(call, NO_APPROVER_RESULT))
            return _CallOutcome(NO_APPROVER_RESULT, stop=NO_APPROVER_RESULT)
        decision = await self._ask(key, call)
        if decision.kind == "run":
            return _CallOutcome(await self._run_and_show(key, call))
        if decision.kind == "cancel":
            await self._post(key, approval_cancelled(decision.reason))
            result = _cancelled_result(decision.reason)
            return _CallOutcome(result, stop=result, end_loop=True)
        await self._post(key, not_run(call, STOPPED_RESULT))
        return _CallOutcome(STOPPED_RESULT, stop=STOPPED_RESULT, end_loop=decision.kind == "other")

    async def _ask(self, key: _Key, call: ToolCall) -> _Decision:
        """Persist and post an approval request, then wait for its answer."""
        waiter: asyncio.Future[_Decision] = asyncio.get_running_loop().create_future()
        self._waiters[key] = waiter
        pending = {"tool_call_id": call.id, "name": call.name, "arguments": call.arguments}
        self._store.save_pending_approval(*key, pending)
        try:
            event_id = await self._post(key, approval_request(call))
            if not waiter.done():
                self._store.save_pending_approval(*key, {**pending, "request_event_id": event_id})
            return await waiter
        except Exception:
            if self._waiters.get(key) is waiter:
                self._store.clear_pending_approval(*key)
            raise
        finally:
            # A cancelled task (shutdown) keeps the persisted copy so a restart reports it.
            if self._waiters.get(key) is waiter:
                del self._waiters[key]

    async def _run_and_show(self, key: _Key, call: ToolCall) -> str:
        await self._post(key, tool_line(call))
        try:
            text, is_error = await self._client.run_tool(call)
        except _CLIENT_ERRORS as exc:
            log.warning("local tool %s failed: %s", call.name, exc)
            text, is_error = f"tool error: {exc}", True
        await self._post(key, tool_result(text, is_error))
        return text


def _shown_answer(turn: StreamAccumulator) -> str:
    answer = turn.content.strip()
    if answer:
        return answer
    if turn.tool_calls:
        return "🔧 using tools"
    return "❌ Local model returned an empty response."


def _cancelled_result(reason: str) -> str:
    return f"not run: cancelled ({reason})"
