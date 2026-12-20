"""Mirror llama.cpp web UI conversations, including tool calls, into Matrix threads."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from typing import Any, Protocol

from slackbot.events import top_level_text
from slackbot.local_chat_store import LocalChatStore
from slackbot.local_history_diff import diff_history, message_text, message_tool_calls
from slackbot.local_tool_messages import tool_line, tool_result

log = logging.getLogger(__name__)

_WEB_PLACEHOLDER_NAME = "New Chat"
_WEB_SOURCE = "llama.cpp Web UI"
_WEB_TITLE_MAX_CHARS = 120
_CHANGED_NOTE = "↩️ changed in the browser"
_BROWSER_REASON = "continued in the browser"


def _web_title(messages: list[dict[str, Any]]) -> str:
    for message in messages:
        if message.get("role") != "user":
            continue
        for line in message_text(message.get("content")).splitlines():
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


class WebMirror:
    """Post what each browser request adds to its conversation's Matrix thread.

    The browser's history wins: it replaces the thread's stored history after each answer.
    """

    def __init__(
        self,
        store: LocalChatStore,
        matrix: _MatrixProto,
        take_over: Callable[[str, str, str], None],
    ) -> None:
        """Create the mirror.

        Args:
            store: Conversation store shared with the Matrix-side loop.
            matrix: Matrix poster.
            take_over: Called with room, thread root and reason before the browser's
                history replaces the stored one; it must stop Matrix-side activity from
                writing to that history.
        """
        self._store = store
        self._matrix = matrix
        self._take_over = take_over
        self._locks: dict[str, asyncio.Lock] = {}
        # Lets a finish take the lock of the conversation its start resolved.
        self._thread_conversations: dict[str, str] = {}

    async def start_web_mirror(
        self,
        room_id: str,
        messages: list[dict[str, Any]],
        conversation_id: str | None,
    ) -> tuple[str, str]:
        """Mirror a browser request's new messages into its thread and open the answer.

        Any Matrix-side activity in the thread is cancelled first. Messages already in the
        last browser snapshot are not posted again; a history that rewrites the snapshot
        gets a short note before the differing messages.

        Returns:
            The thread root and the event id of the placeholder answer message.
        """
        async with self._lock(conversation_id):
            thread_root = await self._web_thread(room_id, conversation_id)
            if conversation_id:
                self._thread_conversations[thread_root] = conversation_id
            await self._set_title(room_id, thread_root, messages)
            await self._post_new_messages(room_id, thread_root, messages)
            response_event = await self._matrix.post_in_thread(thread_root, "…", room_id=room_id)
        return thread_root, response_event

    def _lock(self, conversation_id: str | None) -> contextlib.AbstractAsyncContextManager[object]:
        if not conversation_id:
            return contextlib.nullcontext()
        return self._locks.setdefault(conversation_id, asyncio.Lock())

    async def _set_title(
        self,
        room_id: str,
        thread_root: str,
        messages: list[dict[str, Any]],
    ) -> None:
        title = _web_title(messages)
        if title:
            await self._matrix.edit_top_level(
                thread_root,
                top_level_text(title, _WEB_SOURCE, "active", "local"),
                room_id=room_id,
            )

    async def _post_new_messages(
        self,
        room_id: str,
        thread_root: str,
        messages: list[dict[str, Any]],
    ) -> None:
        """Post what is new since the last snapshot, recording each posted prefix as it goes.

        Saving here keeps an interrupted stream (no finish) from posting the prompt again.
        Saving after every message keeps a start cut off by the proxy's timeout from
        posting the same messages again: the next request posts only the rest.
        """
        diff = diff_history(self._previous_history(room_id, thread_root), messages)
        posted = len(messages) - len(diff.new_messages)
        if diff.diverged:
            await self._matrix.post_in_thread(thread_root, _CHANGED_NOTE, room_id=room_id)
            self._save_browser_history(room_id, thread_root, messages[:posted])
        for message in diff.new_messages:
            await self._post_browser_message(room_id, thread_root, message)
            posted += 1
            self._save_browser_history(room_id, thread_root, messages[:posted])
        self._save_browser_history(room_id, thread_root, messages)

    def _save_browser_history(
        self,
        room_id: str,
        thread_root: str,
        messages: list[dict[str, Any]],
    ) -> None:
        # The browser wins: what Matrix shows of its history replaces the stored one.
        self._store.replace_messages(room_id, thread_root, messages)
        self._store.save_browser_snapshot(room_id, thread_root, messages)

    def _previous_history(self, room_id: str, thread_root: str) -> list[dict[str, Any]]:
        if not self._store.exists(room_id, thread_root):
            return []
        conversation = self._store.load(room_id, thread_root)
        # Threads mirrored before snapshots existed only have their stored history.
        return conversation.browser_snapshot or conversation.messages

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
        messages: list[dict[str, Any]],
        reply: dict[str, Any],
    ) -> None:
        """Store the browser history plus the streamed reply and show the reply.

        A reply with only tool calls turns the placeholder into the first tool line. It runs
        under the conversation's lock, so a following request's start neither interleaves
        with these lines nor gets its snapshot overwritten.
        """
        async with self._lock(self._thread_conversations.get(thread_root)):
            await self._finish(room_id, thread_root, response_event, messages, reply)

    async def _finish(
        self,
        room_id: str,
        thread_root: str,
        response_event: str,
        messages: list[dict[str, Any]],
        reply: dict[str, Any],
    ) -> None:
        if self._store.exists(room_id, thread_root):
            # A Matrix turn started during the browser's stream writes to the old history.
            self._take_over(room_id, thread_root, _BROWSER_REASON)
            snapshot = [*messages, reply]
            self._store.replace_messages(room_id, thread_root, snapshot)
            self._store.save_browser_snapshot(room_id, thread_root, snapshot)
        else:
            log.info("local thread %s was deleted; not storing the browser reply", thread_root)
        lines = [tool_line(call) for call in message_tool_calls(reply)]
        answer = message_text(reply.get("content"))
        if answer:
            lines.insert(0, answer)
        if not lines:
            lines = ["❌ Local model returned an empty response."]
        await self.update_web_mirror(room_id, response_event, lines[0])
        for line in lines[1:]:
            await self._matrix.post_in_thread(thread_root, line, room_id=room_id)

    async def _web_thread(self, room_id: str, conversation_id: str | None) -> str:
        target = self._store.web_thread(conversation_id) if conversation_id else None
        if target is not None and target[0] == room_id:
            self._take_over(room_id, target[1], _BROWSER_REASON)
            return target[1]
        thread_root = await self._matrix.post_top_level(
            top_level_text(_WEB_PLACEHOLDER_NAME, _WEB_SOURCE, "active", "local"),
            room_id=room_id,
        )
        # Recorded before anything else is awaited, so a start cut off later in this request
        # reuses the thread instead of opening another one.
        self._store.create(room_id, thread_root)
        if conversation_id:
            self._store.save_web_thread(conversation_id, room_id, thread_root)
        return thread_root

    async def _post_browser_message(
        self,
        room_id: str,
        thread_root: str,
        message: dict[str, Any],
    ) -> None:
        role = message.get("role")
        text = message_text(message.get("content"))
        if role == "user" and text:
            # as_user marks the event as bridged, so a browser prompt is never read as a reply.
            await self._matrix.post_in_thread(thread_root, text, room_id=room_id, as_user=True)
        elif role == "assistant":
            if text:
                await self._matrix.post_in_thread(thread_root, text, room_id=room_id)
            for call in message_tool_calls(message):
                await self._matrix.post_in_thread(thread_root, tool_line(call), room_id=room_id)
        elif role == "tool":
            await self._matrix.post_in_thread(
                thread_root, tool_result(text, is_error=False), room_id=room_id
            )
