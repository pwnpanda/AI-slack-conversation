from slackbot.local_history_diff import (
    HistoryDiff,
    diff_history,
    normalize_message,
    unanswered_tool_calls,
)
from slackbot.local_llm_stream import ToolCall

USER_1 = {"role": "user", "content": "list files"}
ANSWER_1 = {"role": "assistant", "content": "Here they are"}
USER_2 = {"role": "user", "content": "thanks"}
CALL = {
    "role": "assistant",
    "content": "",
    "tool_calls": [
        {
            "id": "c1",
            "type": "function",
            "function": {"name": "exec_shell_command", "arguments": '{"command": "ls"}'},
        }
    ],
}
RESULT = {"role": "tool", "tool_call_id": "c1", "content": "a.txt"}


def test_extension_posts_only_tail() -> None:
    diff = diff_history([USER_1, ANSWER_1], [USER_1, ANSWER_1, USER_2])

    assert diff == HistoryDiff(diverged=False, new_messages=[USER_2])


def test_first_request_is_all_new() -> None:
    assert diff_history([], [USER_1]) == HistoryDiff(diverged=False, new_messages=[USER_1])


def test_identical_history_has_nothing_new() -> None:
    assert diff_history([USER_1, ANSWER_1], [USER_1, ANSWER_1]) == HistoryDiff(False, [])


def test_tool_round_does_not_repost_prompt() -> None:
    snapshot_after_first_stream = [USER_1, CALL]

    diff = diff_history(snapshot_after_first_stream, [USER_1, CALL, RESULT])

    assert diff == HistoryDiff(diverged=False, new_messages=[RESULT])


def test_parts_and_reasoning_equal_to_plain() -> None:
    resent_answer = {
        "role": "assistant",
        "content": [{"type": "text", "text": "Here they are\n"}],
        "reasoning_content": "The user wants files.",
        "timings": {"predicted_n": 12},
    }
    resent_call = {
        "role": "assistant",
        "content": None,
        "reasoning_content": "Run ls.",
        "tool_calls": [
            {
                "id": "c1",
                "function": {"name": "exec_shell_command", "arguments": '{"command":"ls"}'},
            }
        ],
    }
    resent_result = {
        "role": "tool",
        "tool_call_id": "c1",
        "content": [{"type": "text", "text": "a.txt"}],
    }
    resent_user = {
        "role": "user",
        "content": [
            {"type": "text", "text": "list files"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ],
    }

    diff = diff_history(
        [USER_1, CALL, RESULT, ANSWER_1],
        [resent_user, resent_call, resent_result, resent_answer, USER_2],
    )

    assert diff == HistoryDiff(diverged=False, new_messages=[USER_2])


def test_regenerate_marks_divergence() -> None:
    diff = diff_history([USER_1, ANSWER_1], [USER_1])

    assert diff == HistoryDiff(diverged=True, new_messages=[])


def test_edited_earlier_message_marks_divergence() -> None:
    edited = {"role": "user", "content": "list hidden files"}

    diff = diff_history([USER_1, ANSWER_1, USER_2], [edited, ANSWER_1, USER_2])

    assert diff == HistoryDiff(diverged=True, new_messages=[edited, ANSWER_1, USER_2])


def test_different_tool_call_marks_divergence() -> None:
    other_call = {
        **CALL,
        "tool_calls": [
            {
                "id": "c1",
                "function": {"name": "exec_shell_command", "arguments": '{"command": "pwd"}'},
            }
        ],
    }

    diff = diff_history([USER_1, CALL], [USER_1, other_call])

    assert diff.diverged is True


def test_normalize_message_keeps_only_comparable_fields() -> None:
    assert normalize_message({**CALL, "reasoning_content": "x", "timings": {}}) == {
        "role": "assistant",
        "content": "",
        "tool_calls": (ToolCall("c1", "exec_shell_command", '{"command":"ls"}'),),
    }
    assert normalize_message(RESULT) == {"role": "tool", "content": "a.txt", "tool_call_id": "c1"}
    assert normalize_message({"role": "user", "content": 5}) == {"role": "user", "content": ""}


def test_normalize_message_tolerates_malformed_tool_calls() -> None:
    message = {"role": "assistant", "content": "hi", "tool_calls": ["junk", {"function": None}]}

    assert normalize_message(message) == {
        "role": "assistant",
        "content": "hi",
        "tool_calls": (ToolCall("", "", ""),),
    }


def test_unanswered_tool_calls_of_trailing_round() -> None:
    two_calls = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "c1", "function": {"name": "a", "arguments": "{}"}},
            {"id": "c2", "function": {"name": "b", "arguments": "{}"}},
        ],
    }

    assert unanswered_tool_calls([USER_1, two_calls, RESULT]) == ["c2"]
    assert unanswered_tool_calls([USER_1, CALL, RESULT]) == []
    assert unanswered_tool_calls([USER_1, CALL, RESULT, ANSWER_1]) == []
    assert unanswered_tool_calls([USER_1, ANSWER_1]) == []
    assert unanswered_tool_calls([]) == []
