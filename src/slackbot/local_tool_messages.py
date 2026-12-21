"""Matrix text for local-model tool calls, results and approval requests."""

import json
import re
import unicodedata
from typing import Any

from slackbot.local_llm_stream import ToolCall

MATRIX_RESULT_LIMIT = 3_500
_LINE_DETAIL_LIMIT = 300
_UNPARSEABLE = object()


def _parse_arguments(arguments: str) -> Any:
    if not arguments.strip():
        return {}
    try:
        return json.loads(arguments)
    except ValueError:
        return _UNPARSEABLE


def _command(arguments: Any) -> str | None:
    if isinstance(arguments, dict) and isinstance(arguments.get("command"), str):
        return arguments["command"]
    return None


def _code_block(text: str) -> str:
    # A zero-width space between backticks keeps any text from closing the block early.
    return "```\n" + re.sub("`(?=`)", "`\u200b", text) + "\n```"


def _visible(text: str) -> str:
    """Escape invisible format characters (e.g. bidi overrides) so they cannot reorder text."""
    return "".join(
        f"\\u{ord(char):04x}" if unicodedata.category(char) == "Cf" else char for char in text
    )


def _approval_block(text: str) -> str:
    return _code_block(_visible(text))


def _scalar(value: Any) -> str:
    if isinstance(value, str) and value.isprintable():
        return value
    return json.dumps(value, ensure_ascii=False)


def tool_line(call: ToolCall) -> str:
    """Return a one-line ``🔧 <name> · <command or compact args>`` summary."""
    arguments = _parse_arguments(call.arguments)
    detail = _command(arguments)
    if detail is None:
        if arguments is _UNPARSEABLE:
            detail = call.arguments
        else:
            detail = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
    detail = " ".join(detail.split())
    if len(detail) > _LINE_DETAIL_LIMIT:
        detail = detail[: _LINE_DETAIL_LIMIT - 1] + "…"
    return f"🔧 {call.name} · {detail}"


def tool_result(text: str, is_error: bool) -> str:
    """Return a tool result as a code block, cut to the Matrix display limit."""
    shown = text if text.strip() else "(no output)"
    if len(shown) > MATRIX_RESULT_LIMIT:
        cut = len(shown) - MATRIX_RESULT_LIMIT
        shown = f"{shown[:MATRIX_RESULT_LIMIT]}\n… [{cut} chars cut]"
    block = _code_block(shown)
    return f"❌ tool error\n{block}" if is_error else block


def _argument_blocks(raw: str, arguments: Any) -> list[str]:
    if arguments is _UNPARSEABLE:
        return [_approval_block(raw)]
    command = _command(arguments)
    if command is None:
        return [_approval_block(json.dumps(arguments, ensure_ascii=False, indent=2))]
    blocks = [_approval_block(command)]
    rest = {key: value for key, value in arguments.items() if key not in ("command", "cwd")}
    if rest:
        blocks.append(_approval_block(json.dumps(rest, ensure_ascii=False, indent=2)))
    return blocks


def approval_request(call: ToolCall) -> str:
    """Return the full approval request for a tool call that needs Robin's ``y``.

    Every model-controlled value sits inside a code block, so Matrix's Markdown/HTML
    rendering cannot hide or restyle any part of the request.
    """
    arguments = _parse_arguments(call.arguments)
    header = [f"tool: {_scalar(call.name)}"]
    if _command(arguments) is not None and "cwd" in arguments:
        header.append(f"cwd: {_scalar(arguments['cwd'])}")
    lines = ["🔐 approval needed", _approval_block("\n".join(header))]
    lines.extend(_argument_blocks(call.arguments, arguments))
    lines.append("reply `y` to run, `n` to refuse")
    return "\n".join(lines)


def approval_cancelled(reason: str) -> str:
    return f"🔐 approval cancelled ({reason}); nothing was run"


def not_run(call: ToolCall, result: str) -> str:
    return f"🚫 {call.name} · {result}"


def nothing_to_approve() -> str:
    return "🔐 nothing is waiting for approval"


def round_limit(rounds: int) -> str:
    return f"⚠️ stopped after {rounds} tool rounds"
