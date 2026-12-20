"""Accumulate answer text and tool calls from an OpenAI-style SSE chat stream."""

import json
import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolCall:
    """A complete tool call; ``arguments`` is the raw JSON text."""

    id: str
    name: str
    arguments: str


def _error_text(error: object) -> str:
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return error["message"]
    return str(error)


class StreamAccumulator:
    """Incrementally parses ``data:`` lines of a chat completion stream.

    A mid-stream ``{"error": ...}`` event (llama-server reports e.g. a context overflow
    this way) is kept in ``error``.
    """

    def __init__(self) -> None:
        self.error: str | None = None
        self._buffer = ""
        self._content = ""
        self._partial_calls: dict[int, dict[str, str]] = {}

    @property
    def content(self) -> str:
        return self._content

    @property
    def tool_calls(self) -> list[ToolCall]:
        return [
            ToolCall(call["id"], call["name"], call["arguments"])
            for _, call in sorted(self._partial_calls.items())
        ]

    def feed(self, chunk: str) -> str:
        """Consume a chunk of stream text and return newly added answer text."""
        self._buffer += chunk
        added = ""
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            added += self._consume_line(line.rstrip("\r"))
        self._content += added
        return added

    def assistant_message(self) -> dict[str, Any]:
        """Return the accumulated reply as an OpenAI assistant message."""
        message: dict[str, Any] = {"role": "assistant", "content": self._content}
        calls = self.tool_calls
        if calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments},
                }
                for call in calls
            ]
        return message

    def _consume_line(self, line: str) -> str:
        if not line.startswith("data: "):
            return ""
        data = line.removeprefix("data: ")
        if data == "[DONE]":
            return ""
        try:
            event = json.loads(data)
            if isinstance(event, dict) and "error" in event:
                self.error = _error_text(event["error"])
                return ""
            delta = event["choices"][0]["delta"]
        except (KeyError, IndexError, TypeError, json.JSONDecodeError):
            logger.debug("Ignoring unparseable stream line: %.80s", data)
            return ""
        if not isinstance(delta, dict):
            return ""
        self._add_tool_call_deltas(delta.get("tool_calls"))
        content = delta.get("content")
        return content if isinstance(content, str) else ""

    def _add_tool_call_deltas(self, deltas: object) -> None:
        if not isinstance(deltas, list):
            return
        for delta in deltas:
            if not isinstance(delta, dict):
                continue
            index = delta.get("index", 0)
            call = self._partial_calls.setdefault(
                index if isinstance(index, int) else 0,
                {"id": "", "name": "", "arguments": ""},
            )
            call_id = delta.get("id")
            if isinstance(call_id, str) and call_id:
                call["id"] = call_id
            function = delta.get("function")
            if not isinstance(function, dict):
                continue
            for field in ("name", "arguments"):
                fragment = function.get(field)
                if isinstance(fragment, str):
                    call[field] += fragment
