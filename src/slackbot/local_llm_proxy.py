"""Reverse proxy that mirrors llama.cpp web UI chats into Matrix."""

from __future__ import annotations

import asyncio
import codecs
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import aiohttp
from aiohttp import web

from slackbot.local_llm_stream import StreamAccumulator
from slackbot.local_tool_output import ToolOutputStore, ToolStreamCapper, cap_tool_json

log = logging.getLogger(__name__)

_HOP_BY_HOP_HEADERS = {
    "connection",
    "content-length",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


_STOPPED = "⏹ stopped"
_EDIT_INTERVAL_SECONDS = 0.75
# aiohttp's 1 MiB default rejects chats with pasted images or files with 413.
_MAX_REQUEST_BYTES = 256 * 1024**2


class _MirrorProto(Protocol):
    async def start_web_mirror(
        self,
        room_id: str,
        messages: list[dict[str, Any]],
        conversation_id: str | None,
    ) -> tuple[str, str] | None: ...

    async def update_web_mirror(
        self,
        room_id: str,
        response_event: str,
        answer: str,
    ) -> None: ...

    async def finish_web_mirror(
        self,
        room_id: str,
        thread_root: str,
        response_event: str,
        messages: list[dict[str, Any]],
        reply: dict[str, Any],
    ) -> None: ...


@dataclass(frozen=True)
class _Mirror:
    thread_root: str
    response_event: str
    messages: list[dict[str, Any]]


class _LiveEdits:
    """Edits of the answer placeholder that never hold back the byte stream.

    At most one edit is in flight and edits start at most every ``_EDIT_INTERVAL_SECONDS``;
    text offered meanwhile is dropped, because a later offer or the finish carries the
    newer answer.
    """

    def __init__(self, edit: Callable[[str], Coroutine[Any, Any, None]]) -> None:
        self._edit = edit
        self._task: asyncio.Task[None] | None = None
        self._last_start = float("-inf")

    def offer(self, text: str) -> None:
        """Start an edit with ``text`` unless one is in flight or started too recently."""
        now = asyncio.get_running_loop().time()
        if now - self._last_start < _EDIT_INTERVAL_SECONDS:
            return
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._edit(text))
        self._last_start = now

    async def stop(self) -> None:
        """Cancel the edit in flight so it cannot land after the final text."""
        if self._task is None:
            return
        self._task.cancel()
        await asyncio.wait([self._task])


class LocalLlmProxy:
    """Proxy llama.cpp and mirror browser-originated chat completions.

    Bytes to the browser never wait on Matrix: starting the mirror and finishing it are
    bounded by ``mirror_timeout_seconds``, and live edits run beside the stream.
    """

    def __init__(
        self,
        backend_url: str,
        mirror: _MirrorProto,
        room_id: str,
        mirror_timeout_seconds: float = 5.0,
        *,
        tool_outputs: ToolOutputStore,
    ) -> None:
        self._backend_url = backend_url.removesuffix("/v1").rstrip("/")
        self._mirror = mirror
        self._room_id = room_id
        self._mirror_timeout_seconds = mirror_timeout_seconds
        self._tool_outputs = tool_outputs
        self._session: aiohttp.ClientSession | None = None

    def make_app(self) -> web.Application:
        """Create the proxy application."""
        app = web.Application(client_max_size=_MAX_REQUEST_BYTES)
        app.router.add_route("*", "/{path:.*}", self.handle)
        app.cleanup_ctx.append(self._client_session)
        return app

    async def _client_session(self, _app: web.Application) -> AsyncIterator[None]:
        # No total limit: the web UI keeps event streams open indefinitely, and generations or
        # tool calls can take many minutes. aiohttp's default (300 s total) cut those off. The
        # browser ends a request by disconnecting, which cancels the upstream request too.
        self._session = aiohttp.ClientSession(
            auto_decompress=False, timeout=aiohttp.ClientTimeout(total=None, sock_connect=30)
        )
        yield
        await self._session.close()
        self._session = None

    async def handle(self, request: web.Request) -> web.StreamResponse:
        """Forward one request and mirror eligible chat responses."""
        if self._session is None:
            raise RuntimeError("Local model proxy HTTP session is not initialized")
        body = await request.read()
        target = f"{self._backend_url}/{request.match_info['path']}"
        if request.query_string:
            target = f"{target}?{request.query_string}"
        headers = _forward_headers(request.headers)
        tool_call = _is_tool_call(request)
        if tool_call:
            # The result is rewritten here, so ask for it uncompressed.
            headers = {k: v for k, v in headers.items() if k.lower() != "accept-encoding"}
            # aiohttp would otherwise add "gzip, deflate" itself.
            headers["Accept-Encoding"] = "identity"
        async with self._session.request(
            request.method,
            target,
            headers=headers,
            data=body,
            allow_redirects=False,
        ) as backend:
            if tool_call and backend.status // 100 == 2:
                return await self._tool_response(request, backend)
            messages = _mirror_messages(request, body)
            if backend.status // 100 != 2 or messages is None:
                return await _copy_response(request, backend)
            conversation_id = request.headers.get("X-Conversation-Id") or None
            mirror = await self._start_mirror(messages, conversation_id)
            content_type = backend.headers.get("Content-Type", "")
            if content_type.startswith("text/event-stream"):
                return await self._stream_response(request, backend, mirror)
            return await self._buffered_response(request, backend, mirror)

    async def _tool_response(
        self,
        request: web.Request,
        backend: aiohttp.ClientResponse,
    ) -> web.StreamResponse:
        """Forward a tool result, split into parts if it is too long for the model."""
        headers = _response_headers(backend.headers)
        if not backend.headers.get("Content-Type", "").startswith("text/event-stream"):
            return web.Response(
                body=cap_tool_json(self._tool_outputs, await backend.read()),
                status=backend.status,
                reason=backend.reason,
                headers=headers,
            )
        response = web.StreamResponse(status=backend.status, reason=backend.reason, headers=headers)
        await response.prepare(request)
        capper = ToolStreamCapper(self._tool_outputs)
        try:
            async for chunk in backend.content.iter_any():
                out = capper.feed(chunk)
                if out:
                    await response.write(out)
            await response.write(capper.finish())
            await response.write_eof()
        except ConnectionResetError:
            log.debug("client closed the tool stream for %s", request.path)
        return response

    async def _start_mirror(
        self,
        messages: list[dict[str, Any]],
        conversation_id: str | None,
    ) -> _Mirror | None:
        start = self._mirror.start_web_mirror(self._room_id, messages, conversation_id)
        ids = await self._bounded("start", start)
        if ids is None:
            return None
        return _Mirror(thread_root=ids[0], response_event=ids[1], messages=messages)

    async def _bounded[T](self, step: str, mirror_call: Awaitable[T]) -> T | None:
        """Await one mirror step for at most the mirror timeout; None when it failed."""
        try:
            async with asyncio.timeout(self._mirror_timeout_seconds):
                return await mirror_call
        except TimeoutError:
            log.warning(
                "web UI Matrix mirror %s took over %.1f s; skipped",
                step,
                self._mirror_timeout_seconds,
            )
        except Exception:
            log.exception("failed to %s web UI Matrix mirror", step)
        return None

    async def _stream_response(
        self,
        request: web.Request,
        backend: aiohttp.ClientResponse,
        mirror: _Mirror | None,
    ) -> web.StreamResponse:
        response = web.StreamResponse(
            status=backend.status,
            reason=backend.reason,
            headers=_response_headers(backend.headers),
        )
        await response.prepare(request)
        stream = StreamAccumulator()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        edits = self._live_edits(mirror)
        try:
            async for chunk in backend.content.iter_any():
                await response.write(chunk)
                additions = stream.feed(decoder.decode(chunk))
                if edits is not None and additions:
                    edits.offer(stream.content)
            await response.write_eof()
        except BaseException:
            if mirror is not None and edits is not None:
                await edits.stop()
                # Browser stop, client disconnect or backend drop: don't leave "…" behind.
                await self._bounded("stop", self._update_mirror(mirror.response_event, _STOPPED))
            raise
        if mirror is not None and edits is not None:
            await edits.stop()
            await self._end_mirror(mirror, stream)
        return response

    async def _end_mirror(self, mirror: _Mirror, stream: StreamAccumulator) -> None:
        """Finish the mirror, or show the stream's error event and store nothing."""
        if stream.error is None:
            await self._finish_mirror(mirror, stream.assistant_message())
            return
        log.warning("local model stream ended with an error: %s", stream.error)
        text = f"❌ Local model error: {stream.error}"
        await self._bounded("finish", self._update_mirror(mirror.response_event, text))

    def _live_edits(self, mirror: _Mirror | None) -> _LiveEdits | None:
        if mirror is None:
            return None

        async def edit(text: str) -> None:
            await self._update_mirror(mirror.response_event, text)

        return _LiveEdits(edit)

    async def _buffered_response(
        self,
        request: web.Request,
        backend: aiohttp.ClientResponse,
        mirror: _Mirror | None,
    ) -> web.Response:
        body = await backend.read()
        response = web.Response(
            body=body,
            status=backend.status,
            reason=backend.reason,
            headers=_response_headers(backend.headers),
        )
        # Send the answer before touching Matrix.
        await response.prepare(request)
        await response.write_eof()
        if mirror is not None:
            await self._finish_mirror(mirror, _json_reply(body))
        return response

    async def _update_mirror(self, response_event: str, answer: str) -> None:
        try:
            await self._mirror.update_web_mirror(self._room_id, response_event, answer)
        except Exception:
            log.exception("failed to update web UI Matrix mirror")

    async def _finish_mirror(self, mirror: _Mirror, reply: dict[str, Any]) -> None:
        finish = self._mirror.finish_web_mirror(
            self._room_id,
            mirror.thread_root,
            mirror.response_event,
            mirror.messages,
            reply,
        )
        await self._bounded("finish", finish)


def _forward_headers(headers: Mapping[str, str]) -> dict[str, str]:
    # Host is kept: llama-server refuses tool calls whose Origin differs from Host, and the
    # browser's Origin is this proxy's public address (e.g. 10.0.30.10:8080).
    forwarded = {
        key: value
        for key, value in headers.items()
        if key.lower() not in _HOP_BY_HOP_HEADERS and key.lower() != "x-matrix-mirror"
    }
    return forwarded


def _response_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in headers.items() if key.lower() not in _HOP_BY_HOP_HEADERS}


async def _copy_response(
    request: web.Request,
    backend: aiohttp.ClientResponse,
) -> web.StreamResponse:
    content_type = backend.headers.get("Content-Type", "")
    if content_type.startswith("text/event-stream"):
        response = web.StreamResponse(
            status=backend.status,
            reason=backend.reason,
            headers=_response_headers(backend.headers),
        )
        await response.prepare(request)
        try:
            async for chunk in backend.content.iter_any():
                await response.write(chunk)
            await response.write_eof()
        except ConnectionResetError:
            # The web UI drops its long-lived /v1/stream connections; that is not an error.
            log.debug("client closed the stream for %s", request.path)
        return response
    return web.Response(
        body=await backend.read(),
        status=backend.status,
        reason=backend.reason,
        headers=_response_headers(backend.headers),
    )


def _is_tool_call(request: web.Request) -> bool:
    return request.method == "POST" and request.path.rstrip("/") == "/tools"


def _mirror_messages(request: web.Request, body: bytes) -> list[dict[str, Any]] | None:
    """Return the chat messages of a browser completion request that has a user message."""
    if request.method != "POST" or request.path.rstrip("/") != "/v1/chat/completions":
        return None
    if not _is_browser_request(request):
        return None
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list):
        return None
    messages = [message for message in payload["messages"] if isinstance(message, dict)]
    if not any(message.get("role") == "user" for message in messages):
        return None
    return messages


def _is_browser_request(request: web.Request) -> bool:
    if request.headers.get("X-Matrix-Mirror", "").lower() == "true":
        return True
    return any(
        request.headers.get(name)
        for name in ("Origin", "Referer", "Sec-Fetch-Site", "Sec-Fetch-Mode")
    )


def _json_reply(body: bytes) -> dict[str, Any]:
    try:
        message = json.loads(body)["choices"][0]["message"]
    except (KeyError, IndexError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
        message = None
    if not isinstance(message, dict):
        return {"role": "assistant", "content": ""}
    return message
