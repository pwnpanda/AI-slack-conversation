import json
import os
import re
import time
from pathlib import Path

import pytest

from slackbot.local_tool_output import (
    PART_CHARS,
    RESULT_LIMIT,
    ToolOutputStore,
    ToolStreamCapper,
    cap_tool_json,
)


def _lines(count: int) -> str:
    return "".join(f"line {n:06d} of some tool output\n" for n in range(count))


def _part_paths(result: str) -> tuple[str, str]:
    match = re.search(r"(/work/\.tool-output/\w+)/part-(\d+)\.txt to part-(\d+)\.txt", result)
    assert match, result
    return match.group(1), match.group(3)


def _saved_parts(tmp_path: Path) -> list[str]:
    (folder,) = list(tmp_path.iterdir())
    return [path.read_text(encoding="utf-8") for path in sorted(folder.iterdir())]


def test_result_at_the_limit_passes_unchanged(tmp_path) -> None:
    text = "x" * RESULT_LIMIT
    assert ToolOutputStore(tmp_path).cap(text) == text
    assert list(tmp_path.iterdir()) == []


def test_long_result_becomes_part_one_and_a_note(tmp_path) -> None:
    text = _lines(2_000) + "[exit code: 0]"
    result = ToolOutputStore(tmp_path).cap(text)

    assert len(result) <= RESULT_LIMIT
    assert result.startswith(text[:PART_CHARS])
    assert f"{len(text)} characters" in result
    assert "Last line of the output: [exit code: 0]" in result
    parts = _saved_parts(tmp_path)
    assert "".join(parts) == text
    assert all(len(part) <= PART_CHARS for part in parts)
    folder, last = _part_paths(result)
    assert folder.endswith(next(tmp_path.iterdir()).name)
    assert int(last) == len(parts)


def test_non_ascii_output_is_saved_intact(tmp_path) -> None:
    text = "café ✓ 日本語 😀\n" * 1_000
    ToolOutputStore(tmp_path).cap(text)
    assert "".join(_saved_parts(tmp_path)) == text


def test_note_fits_even_with_a_huge_last_line(tmp_path) -> None:
    text = "a" * 20_000 + "\n" + "z" * 50_000
    result = ToolOutputStore(tmp_path).cap(text)
    assert len(result) <= RESULT_LIMIT
    assert "Last line of the output: " + "z" * 100 in result


def test_part_numbers_keep_their_order_past_99_parts(tmp_path) -> None:
    text = "y" * (PART_CHARS * 120)
    result = ToolOutputStore(tmp_path).cap(text)
    names = sorted(path.name for path in next(tmp_path.iterdir()).iterdir())
    assert names[0] == "part-001.txt" and names[-1] == "part-120.txt"
    assert "part-002.txt to part-120.txt" in result


def test_a_sandbox_dir_too_long_for_the_note_fails_loudly(tmp_path) -> None:
    store = ToolOutputStore(tmp_path, sandbox_dir="/" + "d" * 600)
    with pytest.raises(RuntimeError, match="shorten the sandbox dir"):
        store.cap("q" * (RESULT_LIMIT + 1))


def test_week_old_outputs_are_pruned(tmp_path) -> None:
    old = tmp_path / "old"
    old.mkdir()
    (old / "part-01.txt").write_text("stale")
    week_ago = time.time() - 8 * 24 * 3600
    os.utime(old, (week_ago, week_ago))
    recent = tmp_path / "recent"
    recent.mkdir()

    ToolOutputStore(tmp_path).cap("w" * (RESULT_LIMIT + 1))

    assert not old.exists()
    assert recent.exists()


def test_tool_json_is_capped(tmp_path) -> None:
    body = json.dumps({"plain_text_response": _lines(1_000)}).encode()
    capped = json.loads(cap_tool_json(ToolOutputStore(tmp_path), body))
    assert len(capped["plain_text_response"]) <= RESULT_LIMIT
    assert "read_file" in capped["plain_text_response"]


def test_small_or_non_json_tool_bodies_pass_unchanged(tmp_path) -> None:
    store = ToolOutputStore(tmp_path)
    small = json.dumps({"plain_text_response": "ok"}).encode()
    assert cap_tool_json(store, small) == small
    assert cap_tool_json(store, b"not json") == b"not json"
    assert cap_tool_json(store, b"[1, 2]") == b"[1, 2]"


def _events(raw: bytes) -> list[dict]:
    return [
        json.loads(block.removeprefix("data: "))
        for block in raw.decode().split("\n\n")
        if block.startswith("data: ")
    ]


def _stream(store: ToolOutputStore, chunks: list[str], done: bool = True) -> bytes:
    capper = ToolStreamCapper(store)
    upstream = b"".join(f"data: {json.dumps({'chunk': chunk})}\n\n".encode() for chunk in chunks)
    if done:
        upstream += b'data: {"done": true}\n\n'
    out = b""
    # Feed in uneven slices so events and UTF-8 characters arrive split.
    for start in range(0, len(upstream), 997):
        out += capper.feed(upstream[start : start + 997])
    return out + capper.finish()


def test_short_stream_passes_with_all_its_text(tmp_path) -> None:
    chunks = ["héllo\n" * 900, "[exit code: 0]"]
    events = _events(_stream(ToolOutputStore(tmp_path), chunks))
    text = "".join(event.get("chunk", "") for event in events)
    assert text == "".join(chunks)
    assert events[-1] == {"done": True}


def test_long_stream_is_cut_live_and_ends_with_the_note(tmp_path) -> None:
    chunks = [_lines(40) for _ in range(30)]
    events = _events(_stream(ToolOutputStore(tmp_path), chunks))
    text = "".join(event.get("chunk", "") for event in events)
    assert len(text) <= RESULT_LIMIT
    assert text.startswith("".join(chunks)[:PART_CHARS])
    assert "Output too long" in text
    assert events[-1] == {"done": True}
    assert "".join(_saved_parts(tmp_path)) == "".join(chunks)


def test_stream_without_done_event_still_ends_its_output(tmp_path) -> None:
    chunks = [_lines(40) for _ in range(30)]
    events = _events(_stream(ToolOutputStore(tmp_path), chunks, done=False))
    text = "".join(event.get("chunk", "") for event in events)
    assert len(text) <= RESULT_LIMIT
    assert "Output too long" in text


def test_other_stream_events_pass_through(tmp_path) -> None:
    capper = ToolStreamCapper(ToolOutputStore(tmp_path))
    raw = b'data: {"exec_id": "abc"}\n\n: keepalive\n\n'
    assert capper.feed(raw) + capper.finish() == raw
