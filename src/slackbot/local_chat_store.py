"""File-backed conversation history for local Matrix chats."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TOOL_RESULT_LIMIT = 20_000


def store_tool_result(text: str) -> str:
    """Keep the head and tail of an oversized tool result, marking the cut."""
    if len(text) <= TOOL_RESULT_LIMIT:
        return text
    half = TOOL_RESULT_LIMIT // 2
    cut = len(text) - 2 * half
    return f"{text[:half]}\n… [{cut} chars cut]\n{text[-half:]}"


@dataclass
class LocalConversation:
    """A Matrix thread and its ordered local-model messages."""

    room_id: str
    thread_root: str
    messages: list[dict[str, Any]]
    browser_snapshot: list[dict[str, Any]] = field(default_factory=list)
    pending_approval: dict[str, Any] | None = None


class LocalChatStore:
    """Persist each Matrix conversation as an inspectable JSON file."""

    def __init__(self, directory: str, max_history_chars: int = 150_000) -> None:
        self._directory = Path(directory)
        self._max_history_chars = max_history_chars

    def exists(self, room_id: str, thread_root: str) -> bool:
        return self._path(room_id, thread_root).is_file()

    def create(self, room_id: str, thread_root: str) -> LocalConversation:
        conversation = LocalConversation(room_id=room_id, thread_root=thread_root, messages=[])
        self._save(conversation)
        return conversation

    def append_message(self, room_id: str, thread_root: str, message: dict[str, Any]) -> None:
        conversation = self.load(room_id, thread_root)
        conversation.messages.append(message)
        self._save(conversation)

    def replace_messages(
        self,
        room_id: str,
        thread_root: str,
        messages: list[dict[str, Any]],
    ) -> None:
        if self.exists(room_id, thread_root):
            conversation = self.load(room_id, thread_root)
            conversation.messages = list(messages)
        else:
            conversation = LocalConversation(room_id, thread_root, list(messages))
        self._save(conversation)

    def browser_snapshot(self, room_id: str, thread_root: str) -> list[dict[str, Any]]:
        return self.load(room_id, thread_root).browser_snapshot

    def save_browser_snapshot(
        self,
        room_id: str,
        thread_root: str,
        messages: list[dict[str, Any]],
    ) -> None:
        conversation = self.load(room_id, thread_root)
        conversation.browser_snapshot = list(messages)
        self._save(conversation)

    def pending_approval(self, room_id: str, thread_root: str) -> dict[str, Any] | None:
        return self.load(room_id, thread_root).pending_approval

    def save_pending_approval(
        self,
        room_id: str,
        thread_root: str,
        pending: dict[str, Any],
    ) -> None:
        conversation = self.load(room_id, thread_root)
        conversation.pending_approval = pending
        self._save(conversation)

    def clear_pending_approval(self, room_id: str, thread_root: str) -> None:
        conversation = self.load(room_id, thread_root)
        conversation.pending_approval = None
        self._save(conversation)

    def pending_approvals(self) -> list[tuple[str, str, dict[str, Any]]]:
        found: list[tuple[str, str, dict[str, Any]]] = []
        if not self._directory.is_dir():
            return found
        for path in sorted(self._directory.glob("*.json")):
            if path.name == "web-conversations.json":
                continue
            try:
                conversation = self._load_path(path)
            # One bad file must not stop startup's stale-approval cleanup.
            except (RuntimeError, KeyError, AttributeError, UnicodeDecodeError, OSError) as exc:
                logger.warning("Skipping unreadable local conversation file %s: %r", path, exc)
                continue
            if conversation.pending_approval is not None:
                found.append(
                    (conversation.room_id, conversation.thread_root, conversation.pending_approval)
                )
        return found

    def web_thread(self, conversation_id: str) -> tuple[str, str] | None:
        target = self._load_web_index().get(conversation_id)
        if not isinstance(target, dict):
            return None
        room_id = target.get("room_id")
        thread_root = target.get("thread_root")
        if not isinstance(room_id, str) or not isinstance(thread_root, str):
            return None
        if not self.exists(room_id, thread_root):
            return None
        return room_id, thread_root

    def save_web_thread(self, conversation_id: str, room_id: str, thread_root: str) -> None:
        index = self._load_web_index()
        index[conversation_id] = {"room_id": room_id, "thread_root": thread_root}
        self._write_json(self._directory / "web-conversations.json", index)

    def load(self, room_id: str, thread_root: str) -> LocalConversation:
        return self._load_path(self._path(room_id, thread_root))

    def _load_path(self, path: Path) -> LocalConversation:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise RuntimeError(f"Local conversation does not exist: {path}") from exc
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Local conversation history is invalid JSON: {path}") from exc
        messages = payload.get("messages")
        if not isinstance(messages, list):
            raise RuntimeError(f"Local conversation history has no message list: {path}")
        return LocalConversation(
            room_id=str(payload["room_id"]),
            thread_root=str(payload["thread_root"]),
            messages=messages,
            browser_snapshot=payload.get("browser_snapshot") or [],
            pending_approval=payload.get("pending_approval"),
        )

    def recent_messages(self, room_id: str, thread_root: str) -> list[dict[str, Any]]:
        """Return the newest whole turns that fit the history budget.

        A turn starts at a user message, so a tool call is never separated from its result.
        An over-budget newest turn is returned whole.
        """
        turns: list[list[dict[str, Any]]] = []
        for message in self.load(room_id, thread_root).messages:
            if message.get("role") == "user" or not turns:
                turns.append([])
            turns[-1].append(message)
        selected: list[dict[str, Any]] = []
        used = 0
        for turn in reversed(turns):
            size = sum(len(json.dumps(message)) for message in turn)
            if selected and used + size > self._max_history_chars:
                break
            selected = turn + selected
            used += size
        return selected

    def delete(self, room_id: str, thread_root: str) -> None:
        self._path(room_id, thread_root).unlink(missing_ok=True)
        index = self._load_web_index()
        filtered = {
            key: value
            for key, value in index.items()
            if value != {"room_id": room_id, "thread_root": thread_root}
        }
        if filtered != index:
            self._write_json(self._directory / "web-conversations.json", filtered)

    def _load_web_index(self) -> dict[str, dict[str, str]]:
        path = self._directory / "web-conversations.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Local web conversation index is invalid JSON: {path}") from exc
        if not isinstance(payload, dict):
            raise RuntimeError(f"Local web conversation index is not an object: {path}")
        index: dict[str, dict[str, str]] = {}
        for key, value in payload.items():
            if not isinstance(key, str) or not isinstance(value, dict):
                raise RuntimeError(f"Local web conversation index has an invalid entry: {path}")
            room_id = value.get("room_id")
            thread_root = value.get("thread_root")
            if not isinstance(room_id, str) or not isinstance(thread_root, str):
                raise RuntimeError(f"Local web conversation index has an invalid target: {path}")
            index[key] = {"room_id": room_id, "thread_root": thread_root}
        return index

    def _path(self, room_id: str, thread_root: str) -> Path:
        key = hashlib.sha256(f"{room_id}\0{thread_root}".encode()).hexdigest()
        return self._directory / f"{key}.json"

    def _save(self, conversation: LocalConversation) -> None:
        path = self._path(conversation.room_id, conversation.thread_root)
        payload = {
            "room_id": conversation.room_id,
            "thread_root": conversation.thread_root,
            "messages": conversation.messages,
            "browser_snapshot": conversation.browser_snapshot,
            "pending_approval": conversation.pending_approval,
        }
        self._write_json(path, payload)

    def _write_json(self, path: Path, payload: object) -> None:
        self._directory.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)
