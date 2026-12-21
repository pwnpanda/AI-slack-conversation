"""Matrix conversation controller for the local llama.cpp model."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any, Protocol

from slackbot.local_chat_store import LocalChatStore
from slackbot.local_tool_loop import ToolClient, ToolLoop
from slackbot.local_tool_output import ToolOutputStore
from slackbot.local_tool_policy import ToolPolicy
from slackbot.local_web_mirror import WebMirror

log = logging.getLogger(__name__)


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
        approver: str,
        edit_interval_seconds: float = 0.75,
        *,
        tool_outputs: ToolOutputStore,
    ) -> None:
        self._store = store
        self._matrix = matrix
        self._approver = approver
        self._tools = ToolLoop(
            client,
            store,
            matrix,
            policy,
            approver,
            edit_interval_seconds,
            tool_outputs=tool_outputs,
        )
        self._response_tasks: set[asyncio.Task[None]] = set()
        self.web_mirror = WebMirror(store, matrix, self.browser_takeover)

    def is_conversation(self, room_id: str, thread_root: str) -> bool:
        return self._store.exists(room_id, thread_root)

    def is_approver(self, sender: str) -> bool:
        """True if *sender* may start, continue or delete local conversations."""
        return sender == self._approver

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

    def browser_takeover(self, room_id: str, thread_root: str, reason: str) -> None:
        """Cancel Matrix-side activity whose history the browser's copy replaces.

        A pending approval is cancelled; a running loop stops its model stream at once,
        lets the tool in flight finish and stores nothing more, because the browser's
        history is authoritative.
        """
        if self._tools.cancel(room_id, thread_root, reason, detach=True):
            self._spawn_response(self._tools.announce_cancelled(room_id, thread_root, reason))

    async def cancel_stale_approvals(self) -> None:
        """Cancel every persisted approval left over from a previous bot process."""
        await self._tools.cancel_stale_approvals()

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
