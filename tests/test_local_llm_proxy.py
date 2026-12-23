import asyncio
import contextlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from slackbot.local_llm_proxy import LocalLlmProxy
from slackbot.local_tool_output import ToolOutputStore
from tests.local_llm_fakes import ROBIN, Turn, ask_call, finish, make_manager

# Results in these tests are short, so nothing is ever saved; a write here would fail loudly.
UNUSED_OUTPUTS = ToolOutputStore(Path("/nonexistent/tool-output"))


@dataclass
class FakeMirror:
    starts: list[tuple[str, list[dict[str, Any]], str | None]] = field(default_factory=list)
    updates: list[tuple[str, str, str]] = field(default_factory=list)
    finishes: list[tuple[str, str, str, list[dict[str, Any]], dict[str, Any]]] = field(
        default_factory=list
    )

    async def start_web_mirror(
        self,
        room_id: str,
        messages: list[dict[str, Any]],
        conversation_id: str | None,
    ) -> tuple[str, str]:
        self.starts.append((room_id, messages, conversation_id))
        return "$root", "$response"

    async def update_web_mirror(
        self,
        room_id: str,
        response_event: str,
        answer: str,
    ) -> None:
        self.updates.append((room_id, response_event, answer))

    async def finish_web_mirror(
        self,
        room_id: str,
        thread_root: str,
        response_event: str,
        messages: list[dict[str, Any]],
        reply: dict[str, Any],
    ) -> None:
        self.finishes.append((room_id, thread_root, response_event, messages, reply))


async def _proxy_client(
    aiohttp_server,
    mirror: FakeMirror,
    mirror_timeout_seconds: float = 5.0,
    chunk_delay: float = 0.0,
) -> TestClient:
    async def completion(request: web.Request) -> web.StreamResponse:
        assert request.headers["Authorization"] == "Bearer secret"
        assert "X-Matrix-Mirror" not in request.headers
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for content in ("one", " two"):
            data = {"choices": [{"delta": {"content": content}}]}
            await response.write(f"data: {json.dumps(data)}\n\n".encode())
            await asyncio.sleep(chunk_delay)
        await response.write(b"data: [DONE]\n\n")
        return response

    async def index(_request: web.Request) -> web.Response:
        return web.Response(text="llama UI")

    backend = web.Application()
    backend.router.add_post("/v1/chat/completions", completion)
    backend.router.add_get("/", index)
    backend_server = await aiohttp_server(backend)
    proxy = LocalLlmProxy(
        str(backend_server.make_url("/v1")),
        mirror,
        "!room",
        mirror_timeout_seconds=mirror_timeout_seconds,
        tool_outputs=UNUSED_OUTPUTS,
    )
    server = TestServer(proxy.make_app())
    client = TestClient(server)
    await client.start_server()
    return client


@pytest.mark.asyncio
async def test_browser_stream_is_forwarded_and_mirrored(aiohttp_server) -> None:
    mirror = FakeMirror()
    client = await _proxy_client(aiohttp_server, mirror)
    payload = {
        "messages": [
            {"role": "user", "content": "old"},
            {"role": "assistant", "content": "reply"},
            {"role": "user", "content": "new"},
        ],
        "stream": True,
    }
    try:
        response = await client.post(
            "/v1/chat/completions",
            headers={
                "Authorization": "Bearer secret",
                "Sec-Fetch-Site": "same-origin",
                "X-Conversation-Id": "browser-conversation",
            },
            json=payload,
        )
        body = await response.text()
    finally:
        await client.close()

    assert response.status == 200
    assert "data: [DONE]" in body
    assert mirror.starts == [("!room", payload["messages"], "browser-conversation")]
    assert mirror.finishes == [
        (
            "!room",
            "$root",
            "$response",
            payload["messages"],
            {"role": "assistant", "content": "one two"},
        )
    ]


@pytest.mark.asyncio
async def test_non_browser_request_not_mirrored(aiohttp_server) -> None:
    mirror = FakeMirror()
    client = await _proxy_client(aiohttp_server, mirror)
    try:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret"},
            json={"messages": [{"role": "user", "content": "private"}]},
        )
        await response.read()
    finally:
        await client.close()

    assert response.status == 200
    assert mirror.starts == []


@pytest.mark.asyncio
async def test_non_object_browser_payload_is_forwarded_without_mirroring(aiohttp_server) -> None:
    mirror = FakeMirror()
    client = await _proxy_client(aiohttp_server, mirror)
    try:
        response = await client.post(
            "/v1/chat/completions",
            headers={
                "Authorization": "Bearer secret",
                "Sec-Fetch-Site": "same-origin",
            },
            json=[],
        )
        await response.read()
    finally:
        await client.close()

    assert response.status == 200
    assert mirror.starts == []


@pytest.mark.asyncio
async def test_browser_host_header_reaches_backend(aiohttp_server) -> None:
    # llama-server refuses POST /tools when Origin differs from Host, so the browser's
    # Host (e.g. 10.0.30.10:8080) must reach it unchanged for same-origin tool calls.
    seen: dict[str, str] = {}

    async def tools(request: web.Request) -> web.Response:
        seen["host"] = request.headers["Host"]
        return web.json_response({"plain_text_response": "ok"})

    backend = web.Application()
    backend.router.add_post("/tools", tools)
    backend_server = await aiohttp_server(backend)
    proxy = LocalLlmProxy(
        str(backend_server.make_url("/v1")), FakeMirror(), "!room", tool_outputs=UNUSED_OUTPUTS
    )
    client = TestClient(TestServer(proxy.make_app()))
    await client.start_server()
    try:
        response = await client.post(
            "/tools",
            headers={"Host": "10.0.30.10:8080", "Origin": "http://10.0.30.10:8080"},
            json={"tool": "get_info", "params": {}},
        )
        await response.read()
    finally:
        await client.close()

    assert response.status == 200
    assert seen["host"] == "10.0.30.10:8080"


@pytest.mark.asyncio
async def test_web_ui_assets_are_proxied(aiohttp_server) -> None:
    mirror = FakeMirror()
    client = await _proxy_client(aiohttp_server, mirror)
    try:
        response = await client.get("/")
        body = await response.text()
    finally:
        await client.close()

    assert response.status == 200
    assert body == "llama UI"


@pytest.mark.asyncio
async def test_long_lived_event_stream_outlasts_aiohttp_default_timeout(
    aiohttp_server, monkeypatch
) -> None:
    # The web UI holds /tools/tasks/events open indefinitely, and generations or tool calls can
    # run for many minutes. aiohttp's default 300 s total timeout would cut them; shrink that
    # default so the proxy has to opt out of it explicitly.
    monkeypatch.setattr(aiohttp.client, "DEFAULT_TIMEOUT", aiohttp.ClientTimeout(total=0.2))

    async def events(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(b"data: first\n\n")
        await asyncio.sleep(0.5)
        await response.write(b"data: second\n\n")
        return response

    backend = web.Application()
    backend.router.add_get("/tools/tasks/events", events)
    backend_server = await aiohttp_server(backend)
    proxy = LocalLlmProxy(
        str(backend_server.make_url("/v1")), FakeMirror(), "!room", tool_outputs=UNUSED_OUTPUTS
    )
    client = TestClient(TestServer(proxy.make_app()), timeout=aiohttp.ClientTimeout(total=None))
    await client.start_server()
    try:
        response = await client.get("/tools/tasks/events?conv_ids=abc")
        body = await response.text()
    finally:
        await client.close()

    assert response.status == 200
    assert body == "data: first\n\ndata: second\n\n"


@pytest.mark.asyncio
async def test_multibyte_character_split_across_chunks_arrives_intact(aiohttp_server) -> None:
    line = 'data: {"choices": [{"delta": {"content": "caf\u00e9 \U0001f600"}}]}\n\n'.encode()
    cut = line.index("\u00e9".encode()) + 1
    emoji_cut = line.index("\U0001f600".encode()) + 2

    async def completion(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for part in (line[:cut], line[cut:emoji_cut], line[emoji_cut:]):
            await response.write(part)
            await asyncio.sleep(0.05)
        return response

    backend = web.Application()
    backend.router.add_post("/v1/chat/completions", completion)
    backend_server = await aiohttp_server(backend)
    mirror = FakeMirror()
    proxy = LocalLlmProxy(
        str(backend_server.make_url("/v1")), mirror, "!room", tool_outputs=UNUSED_OUTPUTS
    )
    client = TestClient(TestServer(proxy.make_app()))
    await client.start_server()
    try:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Sec-Fetch-Site": "same-origin"},
            json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
        )
        await response.read()
    finally:
        await client.close()

    assert mirror.finishes[0][4]["content"] == "caf\u00e9 \U0001f600"


BROWSER_HEADERS = {"Sec-Fetch-Site": "same-origin", "X-Conversation-Id": "conv-1::model"}
PROMPT = {"role": "user", "content": "list files"}
CALL: dict[str, Any] = {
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
DROP = "drop"


ERROR_DELTA = {"error": {"code": 500, "message": "context size exceeded"}}


def _sse(deltas: list[dict[str, Any]]) -> bytes:
    """Encode deltas as stream events; ``ERROR_DELTA`` becomes llama-server's error event."""
    events = [
        delta if delta is ERROR_DELTA else {"choices": [{"delta": delta}]} for delta in deltas
    ]
    lines = [f"data: {json.dumps(event)}\n\n" for event in events]
    return ("".join(lines) + "data: [DONE]\n\n").encode()


@dataclass
class ScriptedBackend:
    """Answers each completion with the next scripted delta list, or an HTTP error code."""

    replies: list[list[dict[str, Any]] | int | str] = field(default_factory=list)

    async def completion(self, request: web.Request) -> web.StreamResponse:
        await request.read()
        reply = self.replies.pop(0)
        if isinstance(reply, int) and not isinstance(reply, bool):
            return web.Response(status=reply, text="backend failed")
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        if isinstance(reply, str) and reply == DROP:
            await response.write(_sse([{"content": "partial"}]).split(b"data: [DONE]")[0])
            assert request.transport is not None
            request.transport.close()
            return response
        assert isinstance(reply, list)
        await response.write(_sse(reply))
        return response


async def _manager_proxy(aiohttp_server, tmp_path, backend: ScriptedBackend):
    manager, llama, matrix, store = make_manager(tmp_path)
    app = web.Application()
    app.router.add_post("/v1/chat/completions", backend.completion)
    backend_server = await aiohttp_server(app)
    proxy = LocalLlmProxy(
        str(backend_server.make_url("/v1")),
        manager.web_mirror,
        "!room",
        tool_outputs=UNUSED_OUTPUTS,
    )
    client = TestClient(TestServer(proxy.make_app()))
    await client.start_server()
    return client, manager, llama, matrix, store


async def _browser_post(client: TestClient, messages: list[dict[str, Any]]) -> int:
    response = await client.post(
        "/v1/chat/completions",
        headers=BROWSER_HEADERS,
        json={"messages": messages, "stream": True},
    )
    await response.read()
    return response.status


def _thread_root(store) -> str:
    target = store.web_thread("conv-1::model")
    assert target is not None
    return target[1]


@pytest.mark.asyncio
async def test_browser_tool_round_mirrors_each_step_once(aiohttp_server, tmp_path) -> None:
    tool_delta = {
        "tool_calls": [{"index": 0, "id": "c1", "function": CALL["tool_calls"][0]["function"]}]
    }
    backend = ScriptedBackend([[tool_delta], [{"content": "Found a.txt"}]])
    client, _, _, matrix, store = await _manager_proxy(aiohttp_server, tmp_path, backend)
    try:
        await _browser_post(client, [PROMPT])
        await _browser_post(client, [PROMPT, CALL, RESULT])
    finally:
        await client.close()

    root = _thread_root(store)
    assert matrix.texts(root)[1:] == ["list files", "…", "```\na.txt\n```", "…"]
    assert matrix.user_posts == ["list files"]
    placeholders = [event for event, text, _ in matrix.edits if text.startswith("🔧")]
    assert len(placeholders) == 1
    assert matrix.edits[-1][1] == "Found a.txt"
    assert any(text == "🔧 exec_shell_command · ls" for _, text, _ in matrix.edits)
    final = [PROMPT, CALL, RESULT, {"role": "assistant", "content": "Found a.txt"}]
    assert store.browser_snapshot("!room", root) == final
    assert store.load("!room", root).messages == final


@pytest.mark.asyncio
async def test_browser_prompt_is_posted_as_robin(aiohttp_server, tmp_path) -> None:
    backend = ScriptedBackend([[{"content": "ok"}]])
    client, _, _, matrix, _ = await _manager_proxy(aiohttp_server, tmp_path, backend)
    try:
        await _browser_post(client, [{"role": "user", "content": "y"}])
    finally:
        await client.close()

    assert matrix.user_posts == ["y"]


@pytest.mark.asyncio
async def test_browser_regenerate_posts_changed_note(aiohttp_server, tmp_path) -> None:
    backend = ScriptedBackend([[{"content": "first"}], [{"content": "second"}]])
    client, _, _, matrix, store = await _manager_proxy(aiohttp_server, tmp_path, backend)
    try:
        await _browser_post(client, [PROMPT])
        await _browser_post(client, [PROMPT])
    finally:
        await client.close()

    root = _thread_root(store)
    assert matrix.texts(root)[1:] == ["list files", "…", "↩️ changed in the browser", "…"]
    assert store.load("!room", root).messages == [
        PROMPT,
        {"role": "assistant", "content": "second"},
    ]


@pytest.mark.asyncio
async def test_failed_upstream_keeps_previous_snapshot(aiohttp_server, tmp_path) -> None:
    backend = ScriptedBackend([[{"content": "first"}], 500])
    client, _, _, _, store = await _manager_proxy(aiohttp_server, tmp_path, backend)
    try:
        await _browser_post(client, [PROMPT])
        status = await _browser_post(
            client,
            [
                PROMPT,
                {"role": "assistant", "content": "first"},
                {"role": "user", "content": "more"},
            ],
        )
    finally:
        await client.close()

    assert status == 500
    root = _thread_root(store)
    assert store.browser_snapshot("!room", root) == [
        PROMPT,
        {"role": "assistant", "content": "first"},
    ]


@pytest.mark.asyncio
async def test_browser_request_cancels_matrix_activity(aiohttp_server, tmp_path) -> None:
    backend = ScriptedBackend([[{"content": "first"}], [{"content": "browser answer"}]])
    client, manager, llama, matrix, store = await _manager_proxy(aiohttp_server, tmp_path, backend)
    try:
        await _browser_post(client, [PROMPT])
        root = _thread_root(store)
        llama.turns = [Turn(calls=[ask_call("c9")]), Turn("after")]
        pending = asyncio.create_task(manager.reply("!room", root, "update please", ROBIN))
        await matrix.wait_post("🔐", thread_root=root)

        posts_before = len(matrix.posts)
        cancelled_at: list[int] = []
        mirror = manager.web_mirror
        real_cancel = mirror._take_over

        def spy(room_id: str, thread_root: str, reason: str) -> None:
            cancelled_at.append(len(matrix.posts))
            real_cancel(room_id, thread_root, reason)

        mirror._take_over = spy
        await _browser_post(client, [PROMPT, {"role": "assistant", "content": "first"}, PROMPT])
        await finish(pending)
        await manager.reply("!room", root, "y", ROBIN)
    finally:
        await client.close()

    assert cancelled_at[0] == posts_before
    assert llama.ran == []
    assert any("cancelled (continued in the browser)" in text for text in matrix.texts(root))


@pytest.mark.asyncio
async def test_interrupted_stream_marks_stopped_and_keeps_prompt(aiohttp_server, tmp_path) -> None:
    backend = ScriptedBackend([[{"content": "first"}], DROP, [{"content": "second try"}]])
    client, _, _, matrix, store = await _manager_proxy(aiohttp_server, tmp_path, backend)
    follow_up = [
        PROMPT,
        {"role": "assistant", "content": "first"},
        {"role": "user", "content": "more"},
    ]
    try:
        await _browser_post(client, [PROMPT])
        with contextlib.suppress(aiohttp.ClientError):
            await _browser_post(client, follow_up)
        await _browser_post(client, follow_up)
    finally:
        await client.close()

    root = _thread_root(store)
    assert matrix.user_posts == ["list files", "more"]
    assert matrix.texts(root)[1:] == ["list files", "…", "more", "…", "…"]
    stopped = [text for _, text, _ in matrix.edits if text == "⏹ stopped"]
    assert len(stopped) == 1
    assert matrix.edits[-1][1] == "second try"


@pytest.mark.asyncio
async def test_request_body_over_one_mib_is_forwarded(aiohttp_server) -> None:
    mirror = FakeMirror()
    client = await _proxy_client(aiohttp_server, mirror)
    pasted = "x" * (3 * 1024**2)
    try:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret", "Sec-Fetch-Site": "same-origin"},
            json={"messages": [{"role": "user", "content": pasted}], "stream": True},
        )
        await response.read()
    finally:
        await client.close()

    assert response.status == 200
    assert mirror.starts[0][1][0]["content"] == pasted


@dataclass
class StalledMirror(FakeMirror):
    """A mirror whose Matrix calls never return, like nio retrying a dead homeserver."""

    stall_start: bool = False

    async def start_web_mirror(
        self,
        room_id: str,
        messages: list[dict[str, Any]],
        conversation_id: str | None,
    ) -> tuple[str, str]:
        ids = await super().start_web_mirror(room_id, messages, conversation_id)
        if self.stall_start:
            await asyncio.Event().wait()
        return ids

    async def update_web_mirror(self, room_id: str, response_event: str, answer: str) -> None:
        await super().update_web_mirror(room_id, response_event, answer)
        await asyncio.Event().wait()

    async def finish_web_mirror(
        self,
        room_id: str,
        thread_root: str,
        response_event: str,
        messages: list[dict[str, Any]],
        reply: dict[str, Any],
    ) -> None:
        await super().finish_web_mirror(room_id, thread_root, response_event, messages, reply)
        await asyncio.Event().wait()


async def _timed_browser_stream(client: TestClient, seconds: float) -> tuple[int, str]:
    async with asyncio.timeout(seconds):
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret", "Sec-Fetch-Site": "same-origin"},
            json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
        )
        return response.status, await response.text()


@pytest.mark.asyncio
async def test_stalled_mirror_start_times_out_and_stream_proceeds(aiohttp_server) -> None:
    mirror = StalledMirror(stall_start=True)
    client = await _proxy_client(aiohttp_server, mirror, mirror_timeout_seconds=0.1)
    try:
        status, body = await _timed_browser_stream(client, 2)
    finally:
        await client.close()

    assert status == 200
    assert "data: [DONE]" in body
    assert len(mirror.starts) == 1
    assert mirror.updates == []
    assert mirror.finishes == []


@pytest.mark.asyncio
async def test_stalled_mirror_edits_never_hold_back_the_stream(aiohttp_server) -> None:
    mirror = StalledMirror()
    client = await _proxy_client(aiohttp_server, mirror, mirror_timeout_seconds=1, chunk_delay=0.05)
    try:
        # Well under the mirror timeout: no byte waited for the hanging edit or finish.
        status, body = await _timed_browser_stream(client, 0.5)
    finally:
        async with asyncio.timeout(3):
            await client.close()

    assert status == 200
    assert "data: [DONE]" in body
    assert len(mirror.updates) == 1
    assert len(mirror.finishes) == 1


@pytest.mark.asyncio
async def test_stalled_mirror_finish_never_holds_back_a_buffered_answer(aiohttp_server) -> None:
    async def completion(_request: web.Request) -> web.Response:
        return web.json_response({"choices": [{"message": {"role": "assistant", "content": "ok"}}]})

    backend = web.Application()
    backend.router.add_post("/v1/chat/completions", completion)
    backend_server = await aiohttp_server(backend)
    mirror = StalledMirror()
    proxy = LocalLlmProxy(
        str(backend_server.make_url("/v1")),
        mirror,
        "!room",
        mirror_timeout_seconds=1,
        tool_outputs=UNUSED_OUTPUTS,
    )
    client = TestClient(TestServer(proxy.make_app()))
    await client.start_server()
    try:
        async with asyncio.timeout(0.5):
            response = await client.post(
                "/v1/chat/completions",
                headers={"Sec-Fetch-Site": "same-origin"},
                json={"messages": [{"role": "user", "content": "hi"}]},
            )
            body = await response.json()
    finally:
        async with asyncio.timeout(3):
            await client.close()

    assert body["choices"][0]["message"]["content"] == "ok"
    assert mirror.finishes[0][4] == {"role": "assistant", "content": "ok"}


@pytest.mark.asyncio
async def test_stream_error_event_is_shown_in_the_thread(aiohttp_server, tmp_path) -> None:
    backend = ScriptedBackend([[{"content": "par"}, ERROR_DELTA]])
    client, _, _, matrix, store = await _manager_proxy(aiohttp_server, tmp_path, backend)
    try:
        await _browser_post(client, [PROMPT])
    finally:
        await client.close()

    root = _thread_root(store)
    assert matrix.edits[-1][1] == "❌ Local model error: context size exceeded"
    assert store.load("!room", root).messages == [PROMPT]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_long_tool_result_reaches_the_browser_split(aiohttp_server, tmp_path, stream) -> None:
    output = "".join(f"port {n}/tcp open\n" for n in range(2_000))
    seen: dict[str, str | None] = {}

    async def tools(request: web.Request) -> web.StreamResponse:
        seen["accept-encoding"] = request.headers.get("Accept-Encoding")
        if not (await request.json()).get("stream"):
            return web.json_response({"plain_text_response": output})
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for start in range(0, len(output), 1_000):
            chunk = json.dumps({"chunk": output[start : start + 1_000]})
            await response.write(f"data: {chunk}\n\n".encode())
        await response.write(b'data: {"done": true}\n\n')
        return response

    backend = web.Application()
    backend.router.add_post("/tools", tools)
    backend_server = await aiohttp_server(backend)
    outputs = ToolOutputStore(tmp_path)
    proxy = LocalLlmProxy(
        str(backend_server.make_url("/v1")), FakeMirror(), "!room", tool_outputs=outputs
    )
    client = TestClient(TestServer(proxy.make_app()))
    await client.start_server()
    try:
        response = await client.post(
            "/tools",
            json={"tool": "exec_shell_command", "params": {"command": "nmap"}, "stream": stream},
            headers={"Accept-Encoding": "gzip"},
        )
        body = await response.text()
    finally:
        await client.close()

    if stream:
        events = [json.loads(b.removeprefix("data: ")) for b in body.split("\n\n") if b]
        text = "".join(event.get("chunk", "") for event in events)
        assert events[-1] == {"done": True}
    else:
        text = json.loads(body)["plain_text_response"]
    assert response.status == 200
    assert seen["accept-encoding"] == "identity"
    assert len(text) <= 8_000
    assert "Output too long" in text
    (saved,) = list(tmp_path.iterdir())
    assert "".join(path.read_text() for path in sorted(saved.iterdir())) == output
