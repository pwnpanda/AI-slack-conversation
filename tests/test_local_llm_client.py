import asyncio
import json

import pytest
from aiohttp import web

from slackbot.local_llm_client import LocalLlamaClient
from slackbot.local_llm_stream import ToolCall


@pytest.mark.asyncio
async def test_stream_chat_reads_openai_sse(aiohttp_server) -> None:
    async def completion(request: web.Request) -> web.StreamResponse:
        assert request.headers["Authorization"] == "Bearer secret"
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for content in ("one", " two"):
            data = {"choices": [{"delta": {"content": content}}]}
            await response.write(f"data: {json.dumps(data)}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        return response

    app = web.Application()
    app.router.add_post("/v1/chat/completions", completion)
    server = await aiohttp_server(app)
    client = LocalLlamaClient(str(server.make_url("/v1")), "secret", "local")

    chunks = [chunk async for chunk in client.stream_chat([{"role": "user", "content": "x"}])]

    assert chunks == ["one", " two"]


@pytest.mark.asyncio
async def test_stream_request_has_no_sampling_overrides(aiohttp_server) -> None:
    bodies: list[dict] = []

    async def completion(request: web.Request) -> web.StreamResponse:
        bodies.append(await request.json())
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(b"data: [DONE]\n\n")
        return response

    app = web.Application()
    app.router.add_post("/v1/chat/completions", completion)
    server = await aiohttp_server(app)
    client = LocalLlamaClient(str(server.make_url("/v1")), "secret", "qwen4-35b-a3b")

    [_ async for _ in client.stream_chat([{"role": "user", "content": "x"}])]

    assert "temperature" not in bodies[0]
    assert "max_tokens" not in bodies[0]
    assert bodies[0]["model"] == "qwen4-35b-a3b"


def _tools_app(posts: list[dict], reply: dict) -> web.Application:
    async def list_handler(request: web.Request) -> web.Response:
        assert request.headers["Authorization"] == "Bearer secret"
        entry = {
            "display_name": "Read",
            "tool": "read_file",
            "definition": {"type": "function", "function": {"name": "read_file"}},
        }
        return web.json_response([entry])

    async def run_handler(request: web.Request) -> web.Response:
        assert request.headers["Authorization"] == "Bearer secret"
        posts.append(await request.json())
        return web.json_response(reply)

    app = web.Application()
    app.router.add_get("/tools", list_handler)
    app.router.add_post("/tools", run_handler)
    return app


@pytest.mark.asyncio
async def test_list_tools_returns_definitions(aiohttp_server) -> None:
    server = await aiohttp_server(_tools_app([], {}))
    client = LocalLlamaClient(str(server.make_url("/v1")), "secret", "local")

    tools = await client.list_tools()

    assert tools == [{"type": "function", "function": {"name": "read_file"}}]


@pytest.mark.asyncio
async def test_stream_turn_sends_tools_and_collects_calls(aiohttp_server) -> None:
    bodies: list[dict] = []
    text = "é".encode()

    async def completion(request: web.Request) -> web.StreamResponse:
        bodies.append(await request.json())
        call = {"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": "{}"}}
        events = [
            {"choices": [{"delta": {"content": "h\u00e9llo"}}]},
            {"choices": [{"delta": {"tool_calls": [call]}}]},
        ]
        lines = [f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events]
        payload = "".join(lines).encode()
        payload += b"data: [DONE]\n\n"
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        split = payload.index(text) + 1  # cut inside the multi-byte character
        await response.write(payload[:split])
        await asyncio.sleep(0.05)  # let the client read the first half on its own
        await response.write(payload[split:])
        return response

    app = web.Application()
    app.router.add_post("/v1/chat/completions", completion)
    server = await aiohttp_server(app)
    client = LocalLlamaClient(str(server.make_url("/v1")), "secret", "local")
    seen: list[str] = []

    async def on_text(chunk: str) -> None:
        seen.append(chunk)

    tools = [{"type": "function", "function": {"name": "read_file"}}]
    acc = await client.stream_turn([{"role": "user", "content": "x"}], tools, on_text)

    assert bodies[0]["tools"] == tools
    assert bodies[0]["stream"] is True
    assert "".join(seen) == "h\u00e9llo"
    assert acc.content == "h\u00e9llo"
    assert [(c.id, c.name, c.arguments) for c in acc.tool_calls] == [("c1", "read_file", "{}")]


@pytest.mark.asyncio
async def test_run_tool_plain_text(aiohttp_server) -> None:
    posts: list[dict] = []
    server = await aiohttp_server(_tools_app(posts, {"plain_text_response": "contents"}))
    client = LocalLlamaClient(str(server.make_url("/v1/")), "secret", "local")

    result = await client.run_tool(ToolCall("c1", "read_file", '{"path": "/x"}'))

    assert result == ("contents", False)
    assert posts == [{"tool": "read_file", "params": {"path": "/x"}}]


@pytest.mark.asyncio
async def test_run_tool_empty_arguments_is_empty_params(aiohttp_server) -> None:
    posts: list[dict] = []
    server = await aiohttp_server(_tools_app(posts, {"plain_text_response": "ok"}))
    client = LocalLlamaClient(str(server.make_url("/v1")), "secret", "local")

    await client.run_tool(ToolCall("c1", "get_info", ""))

    assert posts == [{"tool": "get_info", "params": {}}]


@pytest.mark.asyncio
async def test_run_tool_error_is_error(aiohttp_server) -> None:
    server = await aiohttp_server(_tools_app([], {"error": "boom"}))
    client = LocalLlamaClient(str(server.make_url("/v1")), "secret", "local")

    result = await client.run_tool(ToolCall("c1", "read_file", "{}"))

    assert result == ("boom", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", ["{not json", "[1, 2]", '"text"', "null"])
async def test_run_tool_invalid_json_makes_no_request(aiohttp_server, arguments: str) -> None:
    posts: list[dict] = []
    server = await aiohttp_server(_tools_app(posts, {"plain_text_response": "x"}))
    client = LocalLlamaClient(str(server.make_url("/v1")), "secret", "local")

    text, is_error = await client.run_tool(ToolCall("c1", "read_file", arguments))

    assert is_error is True
    assert text.startswith("invalid arguments: ")
    assert posts == []


@pytest.mark.asyncio
async def test_run_tool_http_error_raises(aiohttp_server) -> None:
    async def fail(request: web.Request) -> web.Response:
        return web.Response(status=500, text="kaput")

    app = web.Application()
    app.router.add_post("/tools", fail)
    server = await aiohttp_server(app)
    client = LocalLlamaClient(str(server.make_url("/v1")), "secret", "local")

    with pytest.raises(RuntimeError, match="HTTP 500"):
        await client.run_tool(ToolCall("c1", "read_file", "{}"))


async def _raw_tools_client(aiohttp_server, **kwargs) -> LocalLlamaClient:
    async def handler(request: web.Request) -> web.Response:
        return web.Response(**kwargs)

    app = web.Application()
    app.router.add_post("/tools", handler)
    app.router.add_get("/tools", handler)
    server = await aiohttp_server(app)
    return LocalLlamaClient(str(server.make_url("/v1")), "secret", "local")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"text": "{}", "content_type": "application/json"},
        {"text": "[1]", "content_type": "application/json"},
        {"text": "not json", "content_type": "text/plain"},
        {"text": "not json", "content_type": "application/json"},
    ],
)
async def test_run_tool_malformed_response_raises(aiohttp_server, kwargs: dict) -> None:
    client = await _raw_tools_client(aiohttp_server, **kwargs)

    with pytest.raises(RuntimeError, match="run tool read_file"):
        await client.run_tool(ToolCall("c1", "read_file", "{}"))


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ['[{"tool": "x"}]', '[{"definition": "x"}]', '{"a": 1}'])
async def test_list_tools_malformed_entry_raises(aiohttp_server, body: str) -> None:
    client = await _raw_tools_client(aiohttp_server, text=body, content_type="application/json")

    with pytest.raises(RuntimeError, match="list local tools"):
        await client.list_tools()
