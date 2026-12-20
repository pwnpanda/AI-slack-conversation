"""Matrix conversation controller for the local llama.cpp model."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Coroutine
from typing import Any, Protocol

from slackbot.events import top_level_text
from slackbot.local_chat_store import LocalChatStore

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


class _LlamaProto(Protocol):
    def stream_chat(self, messages: list[dict[str, str]]) -> AsyncIterator[str]: ...


class LocalChatManager:
    """Stream local-model answers into Matrix."""

    def __init__(
        self,
        client: _LlamaProto,
        store: LocalChatStore,
        matrix: _MatrixProto,
        edit_interval_seconds: float = 0.75,
    ) -> None:
        self._client = client
        self._store = store
        self._matrix = matrix
        self._edit_interval_seconds = edit_interval_seconds
        self._lock = asyncio.Lock()
        self._response_tasks: set[asyncio.Task[None]] = set()

    def is_conversation(self, room_id: str, thread_root: str) -> bool:
        return self._store.exists(room_id, thread_root)

    async def start(self, room_id: str, thread_root: str, prompt: str) -> None:
        self._store.create(room_id, thread_root)
        await self.reply(room_id, thread_root, prompt)

    def start_background(self, room_id: str, thread_root: str, prompt: str) -> None:
        self._spawn_response(self.start(room_id, thread_root, prompt))

    async def reply(self, room_id: str, thread_root: str, text: str) -> None:
        async with self._lock:
            self._store.append_message(room_id, thread_root, {"role": "user", "content": text})
            await self._stream_response(room_id, thread_root)

    def reply_background(self, room_id: str, thread_root: str, text: str) -> None:
        self._spawn_response(self.reply(room_id, thread_root, text))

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
        self._store.delete(room_id, thread_root)

    def _spawn_response(self, coroutine: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(self._run_response(coroutine))
        self._response_tasks.add(task)
        task.add_done_callback(self._response_tasks.discard)

    @staticmethod
    async def _run_response(coroutine: Coroutine[Any, Any, None]) -> None:
        try:
            await coroutine
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("background local-model response failed")

    async def _stream_response(self, room_id: str, thread_root: str) -> None:
        event_id = await self._matrix.post_in_thread(thread_root, "…", room_id=room_id)
        messages = self._store.recent_messages(room_id, thread_root)
        answer = ""
        last_edit = asyncio.get_running_loop().time()
        try:
            async for chunk in self._client.stream_chat(messages):
                answer += chunk
                now = asyncio.get_running_loop().time()
                if now - last_edit >= self._edit_interval_seconds:
                    await self._matrix.edit_top_level(event_id, answer, room_id=room_id)
                    last_edit = now
        except Exception as exc:
            log.exception("local model response failed")
            await self._matrix.edit_top_level(
                event_id,
                f"❌ Local model request failed: {exc}",
                room_id=room_id,
            )
            return
        answer = answer.strip()
        if not answer:
            answer = "❌ Local model returned an empty response."
        await self._matrix.edit_top_level(event_id, answer, room_id=room_id)
        self._store.append_message(room_id, thread_root, {"role": "assistant", "content": answer})
