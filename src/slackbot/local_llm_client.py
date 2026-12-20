"""Streaming client for a local llama.cpp server."""

from __future__ import annotations

import codecs
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp

from slackbot.local_llm_stream import StreamAccumulator, ToolCall

logger = logging.getLogger(__name__)


class LocalLlamaClient:
    """Call llama.cpp through its OpenAI-compatible HTTP API."""

    def __init__(self, base_url: str, api_key: str, model: str) -> None:
        self._base_url = base_url.rstrip("/")
        self._root_url = self._base_url.removesuffix("/v1").rstrip("/")
        self._api_key = api_key
        self._model = model
        self._timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_read=300)

    async def stream_chat(self, messages: list[dict[str, str]]) -> AsyncIterator[str]:
        payload = {
            "model": self._model,
            "messages": messages,
            "stream": True,
        }
        async with (
            aiohttp.ClientSession(timeout=self._timeout) as session,
            session.post(
                f"{self._base_url}/chat/completions",
                headers=self._headers(),
                json=payload,
            ) as response,
        ):
            await self._raise_for_status(response, "stream local chat")
            async for raw_line in response.content:
                line = raw_line.decode("utf-8").strip()
                if not line.startswith("data: "):
                    continue
                data = line.removeprefix("data: ")
                if data == "[DONE]":
                    return
                chunk = json.loads(data)
                content = chunk["choices"][0]["delta"].get("content")
                if content:
                    yield str(content)

    async def list_tools(self) -> list[dict[str, Any]]:
        """Return the function definitions of the tools llama-server offers."""
        async with (
            aiohttp.ClientSession(timeout=self._timeout) as session,
            session.get(f"{self._root_url}/tools", headers=self._headers()) as response,
        ):
            await self._raise_for_status(response, "list local tools")
            entries = await response.json()
        return [entry["definition"] for entry in entries]

    async def stream_turn(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], Awaitable[None]],
    ) -> StreamAccumulator:
        """Stream one chat turn, forwarding answer text to ``on_text``."""
        payload = {"model": self._model, "messages": messages, "tools": tools, "stream": True}
        accumulator = StreamAccumulator()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        async with (
            aiohttp.ClientSession(timeout=self._timeout) as session,
            session.post(
                f"{self._base_url}/chat/completions",
                headers=self._headers(),
                json=payload,
            ) as response,
        ):
            await self._raise_for_status(response, "stream local chat")
            async for raw in response.content.iter_any():
                added = accumulator.feed(decoder.decode(raw))
                if added:
                    await on_text(added)
            tail = accumulator.feed(decoder.decode(b"", final=True))
            if tail:
                await on_text(tail)
        return accumulator

    async def run_tool(self, call: ToolCall) -> tuple[str, bool]:
        """Run a tool on llama-server and return ``(text, is_error)``.

        Arguments that are not a JSON object are rejected without any request.
        """
        try:
            params = json.loads(call.arguments) if call.arguments.strip() else {}
        except ValueError as exc:
            return f"invalid arguments: {exc}", True
        if not isinstance(params, dict):
            return f"invalid arguments: expected a JSON object, got {type(params).__name__}", True
        # Tool runs (e.g. nmap) can take minutes, so no total timeout.
        timeout = aiohttp.ClientTimeout(total=None)
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.post(
                f"{self._root_url}/tools",
                headers=self._headers(),
                json={"tool": call.name, "params": params},
            ) as response,
        ):
            await self._raise_for_status(response, f"run tool {call.name}")
            result = await response.json()
        if "error" in result:
            return str(result["error"]), True
        return str(result.get("plain_text_response", "")), False

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    @staticmethod
    async def _raise_for_status(response: aiohttp.ClientResponse, operation: str) -> None:
        if response.status < 400:
            return
        body = (await response.text())[:500]
        raise RuntimeError(f"Failed to {operation}: HTTP {response.status}: {body}")
