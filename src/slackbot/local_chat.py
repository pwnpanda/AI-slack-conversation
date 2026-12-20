"""Matrix conversation controller for the local llama.cpp model."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any, Protocol

from slackbot.events import top_level_text
from slackbot.local_chat_store import LocalChatStore
from slackbot.local_tool_loop import ToolClient, ToolLoop
from slackbot.local_tool_policy import ToolPolicy

log = logging.getLogger(__name__)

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


class LocalChatManager:
    """Stream local-model answers into Matrix threads and run the model's tool calls.

    Tools outside the policy's auto-allow list run only after ``approver`` answers ``y``
    to the request in the thread (see ``slackbot.local_tool_loop``).
    """

    def __init__(
        self,
        client: ToolClient,
        store: LocalChatStore,
        matrix: _MatrixProto,
        policy: ToolPolicy,
        approver: str | None,
        edit_interval_seconds: float = 0.75,
    ) -> None:
        self._store = store
        self._matrix = matrix
        self._tools = ToolLoop(client, store, matrix, policy, approver, edit_interval_seconds)
        self._response_tasks: set[asyncio.Task[None]] = set()

    def is_conversation(self, room_id: str, thread_root: str) -> bool:
        return self._store.exists(room_id, thread_root)

    async def start(self, room_id: str, thread_root: str, prompt: str) -> None:
        self._store.create(room_id, thread_root)
        await self._tools.run_turn(room_id, thread_root, prompt)

    def start_background(self, room_id: str, thread_root: str, prompt: str) -> None:
        self._spawn_response(self.start(room_id, thread_root, prompt))

    async def reply(self, room_id: str, thread_root: str, text: str, sender: str) -> None:
        """Handle a Matrix message in a local thread: an approval answer or a new turn."""
        await self._tools.reply(room_id, thread_root, text, sender)

    def reply_background(self, room_id: str, thread_root: str, text: str, sender: str) -> None:
        self._spawn_response(self.reply(room_id, thread_root, text, sender))

    def cancel_activity(self, room_id: str, thread_root: str, reason: str) -> None:
        """Cancel a pending approval and stop a running loop after the call in flight."""
        if self._tools.cancel(room_id, thread_root, reason):
            self._spawn_response(self._tools.announce_cancelled(room_id, thread_root, reason))

    async def cancel_stale_approvals(self) -> None:
        """Cancel every persisted approval left over from a previous bot process."""
        await self._tools.cancel_stale_approvals()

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
        self._tools.forget(room_id, thread_root)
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
