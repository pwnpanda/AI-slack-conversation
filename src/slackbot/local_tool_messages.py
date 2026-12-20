"""Matrix text for local-model tool calls, results and approval requests."""

import json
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
    # A zero-width space keeps tool output from closing the block early.
    return "```\n" + text.replace("```", "`\u200b``") + "\n```"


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


def _argument_lines(raw: str, arguments: Any) -> list[str]:
    if arguments is _UNPARSEABLE:
        return [_code_block(raw)]
    command = _command(arguments)
    if command is None:
        return [_code_block(json.dumps(arguments, ensure_ascii=False, indent=2))]
    lines = [_code_block(command)]
    if "cwd" in arguments:
        lines.append(f"cwd: {arguments['cwd']}")
    rest = {key: value for key, value in arguments.items() if key not in ("command", "cwd")}
    if rest:
        lines.append(_code_block(json.dumps(rest, ensure_ascii=False, indent=2)))
    return lines


def approval_request(call: ToolCall) -> str:
    """Return the full approval request for a tool call that needs Robin's ``y``."""
    lines = [f"🔐 {call.name} wants to run:"]
    lines.extend(_argument_lines(call.arguments, _parse_arguments(call.arguments)))
    lines.append("reply `y` to run, `n` to refuse")
    return "\n".join(lines)


def approval_cancelled(reason: str) -> str:
    return f"🔐 approval cancelled ({reason}); nothing was run"


def not_run(call: ToolCall, result: str) -> str:
    return f"🚫 {call.name} · {result}"


def round_limit(rounds: int) -> str:
    return f"⚠️ stopped after {rounds} tool rounds"
