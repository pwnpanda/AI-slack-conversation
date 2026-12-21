"""Split oversized tool results into parts the local model reads one at a time.

No tool result handed to the local model is longer than ``RESULT_LIMIT`` characters. A longer
result becomes its first ``PART_CHARS`` characters plus a note; every part is saved as a file
under the sandbox's ``/work`` (``~/llm-work`` in WSL), so the model reads the rest with its
``read_file`` tool, one part per call. Each part fits in one result, so reading one is never
split again unless the model asks ``read_file`` to add line numbers.
"""

from __future__ import annotations

import codecs
import json
import logging
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

RESULT_LIMIT = 8_000
# Part size leaves room for the note within RESULT_LIMIT.
PART_CHARS = 7_500
DEFAULT_HOST_DIR = Path.home() / "llm-work" / ".tool-output"
SANDBOX_DIR = "/work/.tool-output"
_LAST_LINE_CHARS = 160
_KEEP_SECONDS = 7 * 24 * 3600


class ToolOutputStore:
    """Save oversized tool results as numbered parts and describe them to the model."""

    def __init__(self, host_dir: Path, sandbox_dir: str = SANDBOX_DIR) -> None:
        self._host_dir = host_dir
        self._sandbox_dir = sandbox_dir.rstrip("/")

    def cap(self, text: str) -> str:
        """Return *text* unchanged if it fits, else its first part plus the split note."""
        if len(text) <= RESULT_LIMIT:
            return text
        return text[:PART_CHARS] + self.split(text)

    def split(self, text: str) -> str:
        """Save *text* as parts and return the note that follows part 1."""
        parts = [text[start : start + PART_CHARS] for start in range(0, len(text), PART_CHARS)]
        output_id = uuid.uuid4().hex[:12]
        width = max(2, len(str(len(parts))))
        folder = self._host_dir / output_id
        folder.mkdir(parents=True)
        for number, part in enumerate(parts, start=1):
            (folder / f"part-{number:0{width}d}.txt").write_text(part, encoding="utf-8")
        self._prune(keep=output_id)
        log.info("split a %d-char tool result into %d parts: %s", len(text), len(parts), folder)
        first = f"{self._sandbox_dir}/{output_id}/part-{2:0{width}d}.txt"
        last = f"part-{len(parts):0{width}d}.txt"
        note = (
            f"\n\n[Output too long for one tool result: {len(text)} characters in "
            f"{len(parts)} parts of up to {PART_CHARS}; the text above is part 1. Read the "
            f"rest in order with read_file, one part per call: {first} to {last}. "
            f"Last line of the output: {_last_line(text)}]"
        )
        if PART_CHARS + len(note) > RESULT_LIMIT:
            raise RuntimeError(
                f"Tool output note is {len(note)} chars; shorten the sandbox dir "
                f"{self._sandbox_dir!r} so part 1 plus the note fits in {RESULT_LIMIT}"
            )
        return note

    def _prune(self, keep: str) -> None:
        """Delete saved outputs older than a week."""
        cutoff = time.time() - _KEEP_SECONDS
        for folder in self._host_dir.iterdir():
            if folder.name == keep or not folder.is_dir():
                continue
            try:
                if folder.stat().st_mtime < cutoff:
                    shutil.rmtree(folder)
            except OSError:
                log.warning("could not delete old tool output %s", folder, exc_info=True)


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return "(blank)"
    line = lines[-1]
    if len(line) > _LAST_LINE_CHARS:
        return line[: _LAST_LINE_CHARS - 1] + "…"
    return line


def cap_tool_json(store: ToolOutputStore, body: bytes) -> bytes:
    """Cap the text of a ``POST /tools`` JSON response; other bodies pass unchanged."""
    try:
        payload = json.loads(body)
    except ValueError:
        return body
    if not isinstance(payload, dict):
        return body
    changed = False
    for key in ("plain_text_response", "error"):
        value = payload.get(key)
        if isinstance(value, str) and len(value) > RESULT_LIMIT:
            payload[key] = store.cap(value)
            changed = True
    return json.dumps(payload, ensure_ascii=False).encode() if changed else body


class ToolStreamCapper:
    """Cap a streamed tool result: ``data: {"chunk": ...}`` events, then ``{"done": true}``.

    Chunks are forwarded live up to ``PART_CHARS`` characters. Past that the rest is held
    back: if the whole output ends within ``RESULT_LIMIT`` it is sent before the done event,
    otherwise the output is split and the note is sent instead.
    """

    def __init__(self, store: ToolOutputStore) -> None:
        self._store = store
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        self._pending = ""
        self._output: list[str] = []
        self._length = 0
        self._sent = 0
        self._ended = False

    def feed(self, data: bytes) -> bytes:
        """Take raw bytes from upstream and return the bytes to send to the browser."""
        self._pending += self._decoder.decode(data)
        out: list[str] = []
        while "\n\n" in self._pending:
            block, self._pending = self._pending.split("\n\n", 1)
            out.append(self._event(block))
        return "".join(out).encode()

    def finish(self) -> bytes:
        """Return what is left when upstream ends, ending the output if it never said done."""
        self._pending += self._decoder.decode(b"", final=True)
        out = [self._event(self._pending)] if self._pending.strip() else []
        self._pending = ""
        if not self._ended and self._length:
            out.append(self._end_output())
        return "".join(out).encode()

    def _event(self, block: str) -> str:
        payload = _data_payload(block)
        if payload is None:
            return block + "\n\n"
        if isinstance(payload.get("chunk"), str):
            return self._chunk(payload["chunk"])
        if payload.get("done"):
            ending = self._end_output()
            if isinstance(payload.get("error"), str):
                payload["error"] = self._store.cap(payload["error"])
            return ending + _data_event(payload)
        return block + "\n\n"

    def _chunk(self, chunk: str) -> str:
        self._output.append(chunk)
        self._length += len(chunk)
        if self._sent >= PART_CHARS:
            return ""
        text = "".join(self._output)[self._sent : PART_CHARS]
        self._sent += len(text)
        return _data_event({"chunk": text}) if text else ""

    def _end_output(self) -> str:
        self._ended = True
        text = "".join(self._output)
        rest = text[self._sent :] if len(text) <= RESULT_LIMIT else self._store.split(text)
        self._sent = len(text)
        return _data_event({"chunk": rest}) if rest else ""


def _data_payload(block: str) -> dict[str, Any] | None:
    if not block.startswith("data: ") or "\n" in block:
        return None
    try:
        payload = json.loads(block.removeprefix("data: "))
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _data_event(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
