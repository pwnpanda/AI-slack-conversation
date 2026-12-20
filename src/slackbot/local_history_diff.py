"""Compare a browser chat history with the last snapshot mirrored into Matrix."""

import json
from dataclasses import dataclass
from typing import Any

from slackbot.local_llm_stream import ToolCall


def message_text(content: Any) -> str:
    """Return the stripped text of a string or a list of ``{"type": "text"}`` parts."""
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = [
        part["text"]
        for part in content
        if isinstance(part, dict)
        and part.get("type") == "text"
        and isinstance(part.get("text"), str)
    ]
    return "\n".join(parts).strip()


def _canonical_arguments(arguments: Any) -> str:
    # The browser may re-serialize the JSON it got; compare its meaning, not its spacing.
    if not isinstance(arguments, str):
        return ""
    try:
        return json.dumps(json.loads(arguments), sort_keys=True, separators=(",", ":"))
    except ValueError:
        return arguments.strip()


def message_tool_calls(message: dict[str, Any]) -> tuple[ToolCall, ...]:
    """Return the well-formed parts of an assistant message's ``tool_calls``."""
    raw_calls = message.get("tool_calls")
    if not isinstance(raw_calls, list):
        return ()
    calls: list[ToolCall] = []
    for raw in raw_calls:
        if not isinstance(raw, dict):
            continue
        function = raw.get("function")
        function = function if isinstance(function, dict) else {}
        call_id = raw.get("id")
        name = function.get("name")
        calls.append(
            ToolCall(
                call_id if isinstance(call_id, str) else "",
                name if isinstance(name, str) else "",
                _canonical_arguments(function.get("arguments")),
            )
        )
    return tuple(calls)


def normalize_message(message: dict[str, Any]) -> dict[str, Any]:
    """Reduce a chat message to the fields that decide whether two messages are the same.

    Keeps the role, the stripped text content (from a string or text parts), tool calls as
    ``ToolCall`` values and a tool result's ``tool_call_id``. Reasoning, images and any
    other keys are dropped.
    """
    normalized: dict[str, Any] = {
        "role": message.get("role"),
        "content": message_text(message.get("content")),
    }
    calls = message_tool_calls(message)
    if calls:
        normalized["tool_calls"] = calls
    if message.get("role") == "tool":
        normalized["tool_call_id"] = message.get("tool_call_id")
    return normalized


@dataclass(frozen=True)
class HistoryDiff:
    """What a browser request adds to the mirrored snapshot.

    Attributes:
        diverged: The request changed or dropped messages the snapshot already holds.
        new_messages: The request's messages from the first one that differs.
    """

    diverged: bool
    new_messages: list[dict[str, Any]]


def diff_history(snapshot: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> HistoryDiff:
    """Compare normalized messages and return the incoming tail that is new."""
    index = 0
    limit = min(len(snapshot), len(incoming))
    while index < limit and normalize_message(snapshot[index]) == normalize_message(
        incoming[index]
    ):
        index += 1
    return HistoryDiff(diverged=index < len(snapshot), new_messages=list(incoming[index:]))


def unanswered_tool_calls(messages: list[dict[str, Any]]) -> list[str]:
    """Return the call ids of a trailing tool round that have no tool result yet."""
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get("role") == "tool":
            continue
        if message.get("role") != "assistant":
            return []
        answered = {later.get("tool_call_id") for later in messages[index + 1 :]}
        return [call.id for call in message_tool_calls(message) if call.id not in answered]
    return []
