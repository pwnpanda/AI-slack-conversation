import json

from slackbot.local_llm_stream import StreamAccumulator, ToolCall


def _sse(delta: dict) -> str:
    return "data: " + json.dumps({"choices": [{"delta": delta}]}) + "\n\n"


def _tool_delta(index: int, **fields: object) -> str:
    return _sse({"tool_calls": [{"index": index, **fields}]})


def test_text_split_across_chunks() -> None:
    acc = StreamAccumulator()
    line = _sse({"content": "hello"})
    assert acc.feed(line[:12]) == ""
    assert acc.feed(line[12:]) == "hello"
    assert acc.content == "hello"


def test_two_interleaved_tool_calls() -> None:
    acc = StreamAccumulator()
    stream = [
        _tool_delta(0, id="a", function={"name": "bash", "arguments": ""}),
        _tool_delta(1, id="b", function={"name": "read", "arguments": ""}),
        _tool_delta(0, function={"arguments": '{"command":'}),
        _tool_delta(1, function={"arguments": '{"path":'}),
        _tool_delta(1, function={"arguments": '"/etc/hosts"}'}),
        _tool_delta(0, function={"arguments": '"ls"}'}),
        "data: [DONE]\n\n",
    ]
    for piece in stream:
        acc.feed(piece)
    assert acc.tool_calls == [
        ToolCall("a", "bash", '{"command":"ls"}'),
        ToolCall("b", "read", '{"path":"/etc/hosts"}'),
    ]


def test_reasoning_content_ignored() -> None:
    acc = StreamAccumulator()
    assert acc.feed(_sse({"reasoning_content": "thinking"})) == ""
    assert acc.feed(_sse({"reasoning_content": "x", "content": "ok"})) == "ok"
    assert acc.content == "ok"


def test_done_and_garbage_lines_ignored() -> None:
    acc = StreamAccumulator()
    text = 'data: [DONE]\n: keepalive\ndata: {not json\ndata: {"choices": []}\n'
    assert acc.feed(text + _sse({"content": "hi"})) == "hi"
    assert acc.tool_calls == []


def test_assistant_message_shape() -> None:
    acc = StreamAccumulator()
    acc.feed(_sse({"content": "hi"}))
    assert acc.assistant_message() == {"role": "assistant", "content": "hi"}
    acc.feed(_tool_delta(0, id="a", function={"name": "bash", "arguments": "{}"}))
    assert acc.assistant_message() == {
        "role": "assistant",
        "content": "hi",
        "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "bash", "arguments": "{}"}}
        ],
    }


def test_malformed_tool_call_deltas_do_not_raise() -> None:
    acc = StreamAccumulator()
    acc.feed(_tool_delta(0, id=7, function={"name": 5, "arguments": ["x"]}))
    acc.feed(_tool_delta(0, id="a", function={"name": "bash", "arguments": "{}"}))
    acc.feed(_sse({"tool_calls": ["junk", {"index": "x", "function": "bad"}]}))
    assert ToolCall("a", "bash", "{}") in acc.tool_calls


def test_error_event_is_captured() -> None:
    accumulator = StreamAccumulator()
    accumulator.feed(_sse({"content": "par"}))
    error = {"error": {"code": 500, "message": "context size exceeded", "type": "server_error"}}
    accumulator.feed(f"data: {json.dumps(error)}\n\n")

    assert accumulator.error == "context size exceeded"
    assert accumulator.content == "par"


def test_error_event_without_message_is_kept_as_text() -> None:
    accumulator = StreamAccumulator()
    accumulator.feed('data: {"error": "boom"}\n\n')

    assert accumulator.error == "boom"


def test_no_error_by_default() -> None:
    accumulator = StreamAccumulator()
    accumulator.feed(_sse({"content": "ok"}))

    assert accumulator.error is None
