"""Tool loop and approval gate for local-model replies in Matrix threads.

A tool outside the policy's auto-allow list runs only when the approver answers ``y``/``yes``
to a request that this process posted and is still waiting on.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import aiohttp

from slackbot.local_chat_store import LocalChatStore
from slackbot.local_history_diff import unanswered_tool_calls
from slackbot.local_llm_stream import StreamAccumulator, ToolCall
from slackbot.local_tool_messages import (
    approval_cancelled,
    approval_request,
    not_run,
    nothing_to_approve,
    round_limit,
    tool_line,
    tool_result,
)
from slackbot.local_tool_output import ToolOutputStore
from slackbot.local_tool_policy import ToolPolicy

log = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 40
STOPPED_RESULT = "not run: Robin stopped this round"
ABANDONED_RESULT = "not run: round was abandoned"
_YES = frozenset({"y", "yes"})
_NO = frozenset({"n", "no"})
_CLIENT_ERRORS = (RuntimeError, aiohttp.ClientError, TimeoutError)

type _Key = tuple[str, str]


class ThreadPoster(Protocol):
    async def post_in_thread(
        self,
        thread_root: str,
        text: str,
        room_id: str | None = None,
        as_user: bool = False,
    ) -> str: ...

    async def edit_top_level(self, ts: str, text: str, room_id: str | None = None) -> None: ...


class ToolClient(Protocol):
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
    """The approver's answer to one approval request, or its cancellation."""

    kind: Literal["run", "refuse", "other", "cancel"]
    reason: str = ""


@dataclass
class _Run:
    """A tool loop in progress for one conversation.

    A detached run lost its history to the browser: it stores nothing more.
    """

    cancel_reason: str | None = None
    detached: bool = False
    stream_task: asyncio.Task[StreamAccumulator] | None = None


@dataclass
class _ToolRecord:
    """What happened to one call's ``run_tool`` so far, for interrupted rounds."""

    started: bool = False
    result: str | None = None

    def interrupted(self, exc: BaseException) -> str:
        if self.result is not None:
            return self.result
        if self.started:
            return f"interrupted; may have run ({exc!r})"
        return f"not run: interrupted ({exc!r})"


@dataclass(frozen=True)
class _CallOutcome:
    result: str
    stop: str | None = None
    end_loop: bool = False


def _is_approval_word(text: str) -> bool:
    return text.strip().lower() in _YES | _NO


def _cancelled_result(reason: str) -> str:
    return f"not run: cancelled ({reason})"


def _shown_answer(turn: StreamAccumulator) -> str:
    answer = turn.content.strip()
    if answer:
        return answer
    if turn.tool_calls:
        return "🔧 using tools"
    return "❌ Local model returned an empty response."


class ToolLoop:
    """Run model turns and tool calls per conversation, gated by the approver's answers."""

    def __init__(
        self,
        client: ToolClient,
        store: LocalChatStore,
        matrix: ThreadPoster,
        policy: ToolPolicy,
        approver: str,
        edit_interval_seconds: float,
        *,
        tool_outputs: ToolOutputStore,
    ) -> None:
        self._client = client
        self._tool_outputs = tool_outputs
        self._store = store
        self._matrix = matrix
        self._policy = policy
        self._approver = approver
        self._edit_interval_seconds = edit_interval_seconds
        self._locks: dict[_Key, asyncio.Lock] = {}
        self._runs: dict[_Key, _Run] = {}
        self._waiters: dict[_Key, asyncio.Future[_Decision]] = {}

    async def reply(self, room_id: str, thread_root: str, text: str, sender: str) -> None:
        """Route a thread message: approval answer, ignored, or a new model turn.

        Only the approver can answer or start a turn: auto-allowed tools include shell
        access, so another account's message is logged and ignored. A posted request that
        is still waiting takes ``y``/``yes`` (run), ``n``/``no`` (refuse) or other text
        (refuse, then a new turn).
        A bare approval word while a loop runs with nothing waiting is not a new turn; with
        no loop running it is an ordinary message.
        """
        key = (room_id, thread_root)
        if sender != self._approver:
            log.warning("ignoring message from %s in local thread %s", sender, key)
            return
        if await self._consume_approval_answer(key, text):
            return
        if key in self._runs:
            self.cancel(room_id, thread_root, "new message")
        await self.run_turn(room_id, thread_root, text)

    async def run_turn(self, room_id: str, thread_root: str, text: str) -> None:
        """Append a user message and run the model and its tool calls to the end."""
        key = (room_id, thread_root)
        async with self._locks.setdefault(key, asyncio.Lock()):
            if not self._store.exists(*key):
                log.info("local thread %s was deleted; dropping message", key)
                return
            # A round abandoned in the browser or cut off by a crash leaves call ids unanswered.
            for call_id in unanswered_tool_calls(self._store.load(*key).messages):
                result = {"role": "tool", "tool_call_id": call_id, "content": ABANDONED_RESULT}
                self._store.append_message(*key, result)
            self._store.append_message(*key, {"role": "user", "content": text})
            run = _Run()
            self._runs[key] = run
            try:
                await self._tool_loop(key, run)
            finally:
                self._runs.pop(key, None)

    def cancel(self, room_id: str, thread_root: str, reason: str, detach: bool = False) -> bool:
        """Stop the loop after the call in flight and cancel any approval.

        Args:
            room_id: Room of the conversation.
            thread_root: Thread root of the conversation.
            reason: Why, shown in the thread and stored with cancelled calls.
            detach: The stored history was (or is about to be) replaced, e.g. by the
                browser's: the running loop stops its model stream at once and writes
                nothing more to the history.

        Returns:
            True when only a persisted approval with no live loop was cleared; the caller
            then announces the cancellation itself.
        """
        key = (room_id, thread_root)
        run = self._runs.get(key)
        if run is not None:
            if run.cancel_reason is None:
                run.cancel_reason = reason
            if detach:
                run.detached = True
                if run.stream_task is not None:
                    run.stream_task.cancel()
        if key in self._waiters:
            self._resolve(key, _Decision("cancel", reason))
            return False
        if self._has_stale_approval(key):
            self._store.clear_pending_approval(*key)
            return True
        return False

    async def announce_cancelled(self, room_id: str, thread_root: str, reason: str) -> None:
        await self._show((room_id, thread_root), approval_cancelled(reason))

    async def cancel_stale_approvals(self) -> None:
        """Cancel every persisted approval left over from a previous bot process."""
        for room_id, thread_root, pending in self._store.pending_approvals():
            key = (room_id, thread_root)
            if key in self._runs:
                continue
            log.info("cancelling stale approval in %s: %s", key, pending)
            self._store.clear_pending_approval(*key)
            await self._show(key, approval_cancelled("bot restarted"))

    def forget(self, room_id: str, thread_root: str) -> None:
        """Cancel everything for a deleted thread and drop its in-memory state."""
        key = (room_id, thread_root)
        self.cancel(room_id, thread_root, "thread deleted", detach=True)
        # A turn still holding the old lock re-checks that the thread exists and stops.
        self._locks.pop(key, None)

    async def _consume_approval_answer(self, key: _Key, text: str) -> bool:
        """Handle the approver's message as an answer; return True when nothing else follows."""
        if key in self._waiters:
            return self._answer_live_approval(key, text)
        if self._has_stale_approval(key):
            return await self._answer_stale_approval(key, text)
        if key in self._runs and _is_approval_word(text):
            # Most likely a second answer to a request already decided: never a new turn.
            log.info("approval word in %s with nothing waiting; ignored", key)
            await self._show(key, nothing_to_approve())
            return True
        return False

    def _approval_pending(self, key: _Key) -> bool:
        if key in self._waiters:
            return True
        return self._store.exists(*key) and self._store.pending_approval(*key) is not None

    def _has_stale_approval(self, key: _Key) -> bool:
        return key not in self._runs and self._approval_pending(key)

    def _answer_live_approval(self, key: _Key, text: str) -> bool:
        """Resolve the waiting request; return False when the text is also a new message."""
        answer = text.strip().lower()
        if answer in _YES:
            self._resolve(key, _Decision("run"))
            return True
        if answer in _NO:
            self._resolve(key, _Decision("refuse"))
            return True
        self._resolve(key, _Decision("other"))
        return False

    async def _answer_stale_approval(self, key: _Key, text: str) -> bool:
        """Cancel a request nobody waits for; return False when the text is a new message."""
        self._store.clear_pending_approval(*key)
        await self._show(key, approval_cancelled("bot restarted"))
        return _is_approval_word(text)

    def _resolve(self, key: _Key, decision: _Decision) -> None:
        waiter = self._waiters.pop(key)
        self._clear_pending(key)
        if not waiter.done():
            waiter.set_result(decision)

    def _clear_pending(self, key: _Key) -> None:
        if self._store.exists(*key):
            self._store.clear_pending_approval(*key)

    async def _post(self, key: _Key, text: str) -> str | None:
        room_id, thread_root = key
        if not self._store.exists(room_id, thread_root):
            log.info("not posting to deleted local thread %s", key)
            return None
        return await self._matrix.post_in_thread(thread_root, text, room_id=room_id)

    async def _show(self, key: _Key, text: str) -> None:
        """Post a display-only message; a Matrix failure is logged, not raised."""
        try:
            await self._post(key, text)
        except Exception:
            log.exception("posting to local thread %s failed", key)

    async def _tool_loop(self, key: _Key, run: _Run) -> None:
        try:
            tools = await self._client.list_tools()
        except _CLIENT_ERRORS as exc:
            log.warning("listing local tools failed: %s", exc)
            await self._show(key, f"❌ Local model request failed: {exc}")
            return
        for _ in range(MAX_TOOL_ROUNDS):
            if run.cancel_reason is not None:
                return
            calls = await self._model_turn(key, run, tools)
            if not calls:
                return
            if not await self._tool_round(key, run, calls):
                return
        await self._show(key, round_limit(MAX_TOOL_ROUNDS))

    async def _model_turn(
        self, key: _Key, run: _Run, tools: list[dict[str, Any]]
    ) -> list[ToolCall]:
        """Stream one model answer into a new message; return the tool calls it made."""
        room_id, thread_root = key
        event_id = await self._matrix.post_in_thread(thread_root, "…", room_id=room_id)
        try:
            messages = self._store.recent_messages(*key)
            turn = await self._stream(run, messages, tools, self._live_edits(event_id, room_id))
            if turn is not None and turn.error is not None:
                raise RuntimeError(turn.error)
        except Exception as exc:
            log.exception("local model response failed")
            text = f"❌ Local model request failed: {exc}"
            await self._matrix.edit_top_level(event_id, text, room_id=room_id)
            return []
        if turn is None:
            await self._edit_answer(event_id, room_id, f"⏹ stopped ({run.cancel_reason})")
            return []
        await self._edit_answer(event_id, room_id, _shown_answer(turn))
        if run.detached or not self._store.exists(*key):
            return []
        # No await between storing the calls and answering them in _tool_round.
        self._store.append_message(*key, turn.assistant_message())
        return turn.tool_calls

    def _live_edits(self, event_id: str, room_id: str) -> Callable[[str], Awaitable[None]]:
        """Return an ``on_text`` callback that edits the answer message as text arrives."""
        answer = ""
        last_edit = asyncio.get_running_loop().time()

        async def on_text(chunk: str) -> None:
            nonlocal answer, last_edit
            answer += chunk
            now = asyncio.get_running_loop().time()
            if now - last_edit >= self._edit_interval_seconds:
                await self._matrix.edit_top_level(event_id, answer, room_id=room_id)
                last_edit = now

        return on_text

    async def _stream(
        self,
        run: _Run,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], Awaitable[None]],
    ) -> StreamAccumulator | None:
        """Stream one model turn as a task a detaching cancel can stop; None when stopped."""
        if run.detached:
            return None
        task = asyncio.create_task(self._client.stream_turn(messages, tools, on_text))
        run.stream_task = task
        try:
            await asyncio.wait([task])
        finally:
            run.stream_task = None
            task.cancel()
        if task.cancelled():
            return None
        return task.result()

    async def _edit_answer(self, event_id: str, room_id: str, text: str) -> None:
        try:
            await self._matrix.edit_top_level(event_id, text, room_id=room_id)
        except Exception:
            log.exception("editing local answer %s failed", event_id)

    async def _tool_round(self, key: _Key, run: _Run, calls: list[ToolCall]) -> bool:
        """Answer every call of one round; return True when the model should go on.

        If anything raises, every call still without a stored result gets its real result
        (when the tool already returned) or an "interrupted" note before the exception
        propagates, so the stored history stays valid and truthful.
        """
        answered = 0
        record = _ToolRecord()
        try:
            stop: str | None = None
            end_loop = False
            for call in calls:
                record = _ToolRecord()
                if stop is None and run.cancel_reason is not None:
                    stop, end_loop = _cancelled_result(run.cancel_reason), True
                if stop is not None:
                    result = stop
                else:
                    outcome = await self._handle_call(key, run, call, record)
                    result, stop = outcome.result, outcome.stop
                    end_loop = end_loop or outcome.end_loop
                self._store_result(key, run, call, result)
                answered += 1
        except BaseException as exc:
            for call in calls[answered : answered + 1]:
                self._store_result(key, run, call, record.interrupted(exc))
            for call in calls[answered + 1 :]:
                self._store_result(key, run, call, _ToolRecord().interrupted(exc))
            raise
        return self._store.exists(*key) and not end_loop and run.cancel_reason is None

    def _store_result(self, key: _Key, run: _Run, call: ToolCall, result: str) -> None:
        if run.detached or not self._store.exists(*key):
            return
        message = {
            "role": "tool",
            "tool_call_id": call.id,
            "content": self._tool_outputs.cap(result),
        }
        self._store.append_message(*key, message)

    async def _handle_call(
        self, key: _Key, run: _Run, call: ToolCall, record: _ToolRecord
    ) -> _CallOutcome:
        if not self._policy.needs_approval(call.name):
            return _CallOutcome(await self._run_and_show(key, call, record))
        decision = await self._ask(key, run, call)
        if decision.kind == "run":
            return _CallOutcome(await self._run_and_show(key, call, record))
        if decision.kind == "cancel":
            await self._show(key, approval_cancelled(decision.reason))
            result = _cancelled_result(decision.reason)
            return _CallOutcome(result, stop=result, end_loop=True)
        await self._show(key, not_run(call, STOPPED_RESULT))
        return _CallOutcome(STOPPED_RESULT, stop=STOPPED_RESULT, end_loop=decision.kind == "other")

    async def _ask(self, key: _Key, run: _Run, call: ToolCall) -> _Decision:
        """Persist and post an approval request, then wait for its answer.

        The waiter is armed only after the request is posted, so an answer sent before
        Robin could see the request never approves it.
        """
        pending = {"tool_call_id": call.id, "name": call.name, "arguments": call.arguments}
        self._store.save_pending_approval(*key, pending)
        try:
            event_id = await self._post(key, approval_request(call))
        except Exception:
            self._clear_pending(key)
            raise
        if run.cancel_reason is not None or event_id is None:
            self._clear_pending(key)
            return _Decision("cancel", run.cancel_reason or "thread deleted")
        waiter: asyncio.Future[_Decision] = asyncio.get_running_loop().create_future()
        self._waiters[key] = waiter
        self._store.save_pending_approval(*key, {**pending, "request_event_id": event_id})
        try:
            return await waiter
        finally:
            # A cancelled task (shutdown) keeps the persisted copy so a restart reports it.
            if self._waiters.get(key) is waiter:
                del self._waiters[key]

    async def _run_and_show(self, key: _Key, call: ToolCall, record: _ToolRecord) -> str:
        await self._show(key, tool_line(call))
        record.started = True
        try:
            text, is_error = await self._client.run_tool(call)
        except _CLIENT_ERRORS as exc:
            log.warning("local tool %s failed: %s", call.name, exc)
            text, is_error = f"tool error: {exc}", True
        record.result = text
        await self._show(key, tool_result(text, is_error))
        return text
