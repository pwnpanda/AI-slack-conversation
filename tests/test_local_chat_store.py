import json
from pathlib import Path

from slackbot.local_chat_store import TOOL_RESULT_LIMIT, LocalChatStore, store_tool_result

ROOM = "!room:srv"
THREAD = "$thread"


def _turn(index: int, size: int) -> list[dict]:
    call_id = f"call_{index}"
    return [
        {"role": "user", "content": f"question {index}"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "t", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": "x" * size},
        {"role": "assistant", "content": f"answer {index}"},
    ]


def test_budget_drops_whole_turns(tmp_path: Path) -> None:
    store = LocalChatStore(str(tmp_path))
    store.create(ROOM, THREAD)
    messages = [m for i in range(20) for m in _turn(i, 20_000)]
    store.replace_messages(ROOM, THREAD, messages)

    recent = store.recent_messages(ROOM, THREAD)

    assert 0 < len(recent) < len(messages)
    assert recent[0]["role"] == "user"
    assert recent[-1] == messages[-1]
    call_ids = {c["id"] for m in recent for c in m.get("tool_calls", [])}
    result_ids = {m["tool_call_id"] for m in recent if m["role"] == "tool"}
    assert call_ids == result_ids
    assert sum(len(json.dumps(m)) for m in recent) <= 150_000


def test_single_huge_turn_kept(tmp_path: Path) -> None:
    store = LocalChatStore(str(tmp_path), max_history_chars=1_000)
    store.create(ROOM, THREAD)
    old = _turn(0, 10)
    huge = _turn(1, 5_000)
    store.replace_messages(ROOM, THREAD, [*old, *huge])

    assert store.recent_messages(ROOM, THREAD) == huge


def test_old_text_only_files_load(tmp_path: Path) -> None:
    store = LocalChatStore(str(tmp_path))
    store.create(ROOM, THREAD)
    path = next(tmp_path.glob("*.json"))
    old = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]
    path.write_text(
        json.dumps({"room_id": ROOM, "thread_root": THREAD, "messages": old}),
        encoding="utf-8",
    )

    assert store.recent_messages(ROOM, THREAD) == old
    assert store.browser_snapshot(ROOM, THREAD) == []
    assert store.pending_approval(ROOM, THREAD) is None


def test_append_message_persists(tmp_path: Path) -> None:
    store = LocalChatStore(str(tmp_path))
    store.create(ROOM, THREAD)
    store.append_message(ROOM, THREAD, {"role": "user", "content": "hi"})

    assert store.load(ROOM, THREAD).messages == [{"role": "user", "content": "hi"}]


def test_snapshot_and_pending_roundtrip(tmp_path: Path) -> None:
    store = LocalChatStore(str(tmp_path))
    store.create(ROOM, THREAD)
    snapshot = [{"role": "user", "content": "hi"}]
    pending = {"tool_call_id": "c1", "name": "send"}

    store.save_browser_snapshot(ROOM, THREAD, snapshot)
    store.save_pending_approval(ROOM, THREAD, pending)
    store.append_message(ROOM, THREAD, {"role": "user", "content": "more"})

    assert store.browser_snapshot(ROOM, THREAD) == snapshot
    assert store.pending_approval(ROOM, THREAD) == pending
    store.clear_pending_approval(ROOM, THREAD)
    assert store.pending_approval(ROOM, THREAD) is None
    assert store.browser_snapshot(ROOM, THREAD) == snapshot


def test_pending_approvals_lists_all(tmp_path: Path) -> None:
    store = LocalChatStore(str(tmp_path))
    store.create(ROOM, "$a")
    store.create(ROOM, "$b")
    store.create(ROOM, "$c")
    store.save_pending_approval(ROOM, "$a", {"n": 1})
    store.save_pending_approval(ROOM, "$b", {"n": 2})

    found = sorted(store.pending_approvals(), key=lambda item: item[1])

    assert found == [(ROOM, "$a", {"n": 1}), (ROOM, "$b", {"n": 2})]


def test_store_tool_result_truncates() -> None:
    text = "a" * 1_000_000

    result = store_tool_result(text)

    assert len(result) <= TOOL_RESULT_LIMIT + 100
    assert f"… [{1_000_000 - TOOL_RESULT_LIMIT} chars cut]" in result


def test_store_tool_result_keeps_short_text() -> None:
    assert store_tool_result("short") == "short"
