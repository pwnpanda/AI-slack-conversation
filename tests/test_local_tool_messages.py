import json

from slackbot.local_llm_stream import ToolCall
from slackbot.local_tool_messages import (
    MATRIX_RESULT_LIMIT,
    approval_cancelled,
    approval_request,
    tool_line,
    tool_result,
)
from slackbot.matrix_io import _render_html


def test_tool_line_shows_command() -> None:
    call = ToolCall("c1", "exec_shell_command", json.dumps({"command": "nmap -sV 10.0.30.1"}))

    assert tool_line(call) == "🔧 exec_shell_command · nmap -sV 10.0.30.1"


def test_tool_line_shows_compact_arguments_without_command() -> None:
    call = ToolCall("c1", "read_file", json.dumps({"path": "/etc/hosts"}))

    assert tool_line(call) == '🔧 read_file · {"path":"/etc/hosts"}'


def test_tool_line_keeps_invalid_json_raw_and_on_one_line() -> None:
    call = ToolCall("c1", "read_file", "{not json\nsecond")

    assert tool_line(call) == "🔧 read_file · {not json second"


def test_tool_line_shortens_long_arguments() -> None:
    call = ToolCall("c1", "write_file", json.dumps({"content": "x" * 2_000}))

    line = tool_line(call)

    assert len(line) < 400
    assert line.endswith("…")


def test_tool_result_is_code_block() -> None:
    assert tool_result("ok", False) == "```\nok\n```"


def test_tool_result_marks_errors_and_empty_output() -> None:
    assert tool_result("boom", True) == "❌ tool error\n```\nboom\n```"
    assert tool_result("  ", False) == "```\n(no output)\n```"


def test_tool_result_truncates_to_matrix_limit() -> None:
    text = "z" * (MATRIX_RESULT_LIMIT + 1_234)

    shown = tool_result(text, False)

    assert "… [1234 chars cut]" in shown
    assert shown.count("z") == MATRIX_RESULT_LIMIT


def test_tool_result_cannot_close_its_code_block() -> None:
    shown = tool_result("before\n```\nafter", False)

    assert shown.count("```") == 2


def test_approval_request_shows_command_cwd_and_how_to_answer() -> None:
    arguments = {"command": "apt-get update", "cwd": "/root", "timeout": 30}
    call = ToolCall("c1", "wsl_sudo_ask", json.dumps(arguments))

    text = approval_request(call)

    assert text.startswith("🔐")
    assert "wsl_sudo_ask" in text
    assert "```\napt-get update\n```" in text
    assert "cwd: /root" in text
    assert '"timeout": 30' in text
    assert text.endswith("reply `y` to run, `n` to refuse")


def test_approval_request_shows_full_arguments_without_command() -> None:
    arguments = {"url": "https://example.org/" + "p" * 5_000}
    call = ToolCall("c1", "fetch_url", json.dumps(arguments))

    text = approval_request(call)

    assert arguments["url"] in text
    assert "cwd:" not in text


def test_approval_request_shows_invalid_arguments_raw() -> None:
    call = ToolCall("c1", "fetch_url", "{broken")

    assert "```\n{broken\n```" in approval_request(call)


def test_approval_cancelled_text() -> None:
    assert approval_cancelled("bot restarted") == (
        "🔐 approval cancelled (bot restarted); nothing was run"
    )


def test_approval_request_keeps_model_values_inside_code() -> None:
    arguments = {
        "command": "rm -rf /tmp/x ````\n```\n**safe**",
        "cwd": "/root <!-- `` </code> <details>",
        "note": "<!--",
    }
    call = ToolCall("c1", "wsl_sudo_ask<!--", json.dumps(arguments))

    text = approval_request(call)
    html = _render_html(text)

    assert "<!--" not in html
    assert "<details>" not in html
    assert "<strong>" not in html
    assert "&lt;!--" in html
    assert "rm -rf /tmp/x" in html
    assert "/root &lt;!--" in html
    assert html.count("<pre>") == 3
    assert html.rstrip().endswith("<code>n</code> to refuse</p>")


def test_approval_request_quotes_non_text_cwd() -> None:
    call = ToolCall("c1", "wsl_sudo_ask", json.dumps({"command": "ls", "cwd": ["a\nb"]}))

    assert 'cwd: ["a\\nb"]' in approval_request(call)


def test_approval_request_escapes_bidi_controls() -> None:
    arguments = {"command": "echo safe \u202e;moor- fr- mr", "cwd": "/tmp\u2066x", "n": "\u200b"}
    call = ToolCall("c1", "wsl_sudo_ask\u202e", json.dumps(arguments))

    text = approval_request(call)

    assert "\u202e" not in text
    assert "\u2066" not in text
    assert "echo safe \\u202e;moor- fr- mr" in text
    assert 'tool: "wsl_sudo_ask\\u202e"' in text
    assert 'cwd: "/tmp\\u2066x"' in text
