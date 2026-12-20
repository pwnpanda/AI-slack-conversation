import asyncio

import pytest

from tests.local_llm_fakes import ROBIN, make_manager


@pytest.mark.asyncio
async def test_start_streams_answer_and_persists_history(tmp_path) -> None:
    manager, llama, matrix, store = make_manager(tmp_path)

    await manager.start("!room", "$root", "Say hello")

    assert manager.is_conversation("!room", "$root") is True
    assert matrix.posts == [("$root", "…", "!room")]
    assert matrix.edits[-1][1] == "Hello there"
    conversation = store.load("!room", "$root")
    assert conversation.messages == [
        {"role": "user", "content": "Say hello"},
        {"role": "assistant", "content": "Hello there"},
    ]
    assert llama.requests[0] == [{"role": "user", "content": "Say hello"}]


@pytest.mark.asyncio
async def test_reply_sends_existing_history_to_model(tmp_path) -> None:
    manager, llama, _, _ = make_manager(tmp_path)
    await manager.start("!room", "$root", "First")

    await manager.reply("!room", "$root", "Second", ROBIN)

    sent = llama.requests[-1]
    assert [message["content"] for message in sent] == [
        "First",
        "Hello there",
        "Second",
    ]


@pytest.mark.asyncio
async def test_web_mirror_creates_continuable_matrix_thread(tmp_path) -> None:
    manager, _, matrix, store = make_manager(tmp_path)
    history = [
        {"role": "user", "content": "Earlier question"},
        {"role": "assistant", "content": "Earlier answer"},
        {"role": "user", "content": "Browser prompt"},
    ]

    thread_root, response_event = await manager.web_mirror.start_web_mirror(
        "!room",
        history,
        "browser-conversation",
    )
    await manager.web_mirror.update_web_mirror("!room", response_event, "Browser")
    await manager.web_mirror.finish_web_mirror(
        "!room",
        thread_root,
        response_event,
        history,
        {"role": "assistant", "content": "Browser answer"},
    )

    assert matrix.posts[0][1] == "🟢 Local: New Chat  ·  llama.cpp Web UI"
    assert matrix.top_level_user_flags == [False]
    assert matrix.texts(thread_root)[1:] == [
        "Earlier question",
        "Earlier answer",
        "Browser prompt",
        "…",
    ]
    assert matrix.user_posts == ["Earlier question", "Browser prompt"]
    assert matrix.edits[0] == (
        thread_root,
        "🟢 Local: Earlier question  ·  llama.cpp Web UI",
        "!room",
    )
    assert manager.is_conversation("!room", thread_root) is True
    assert store.load("!room", thread_root).messages == [
        *history,
        {"role": "assistant", "content": "Browser answer"},
    ]

    next_history = [*history, {"role": "assistant", "content": "Browser answer"}]
    next_history.append({"role": "user", "content": "Follow-up"})
    reused_root, _ = await manager.web_mirror.start_web_mirror(
        "!room",
        next_history,
        "browser-conversation",
    )

    assert reused_root == thread_root
    assert matrix.posts[-2] == (thread_root, "Follow-up", "!room")
    assert matrix.user_posts == ["Earlier question", "Browser prompt", "Follow-up"]


def test_delete_removes_persisted_conversation(tmp_path) -> None:
    manager, _, _, store = make_manager(tmp_path)
    store.create("!room", "$root")

    manager.delete("!room", "$root")

    assert manager.is_conversation("!room", "$root") is False


@pytest.mark.asyncio
async def test_legacy_thread_without_snapshot_posts_only_new_messages(tmp_path) -> None:
    manager, _, matrix, store = make_manager(tmp_path)
    old = [{"role": "user", "content": "Old"}, {"role": "assistant", "content": "Old answer"}]
    store.replace_messages("!room", "$legacy", old)
    store.save_web_thread("conv", "!room", "$legacy")

    await manager.web_mirror.start_web_mirror(
        "!room", [*old, {"role": "user", "content": "New"}], "conv"
    )

    assert matrix.texts("$legacy") == ["New", "…"]


@pytest.mark.asyncio
async def test_concurrent_starts_share_thread_and_post_tail_once(tmp_path) -> None:
    manager, _, matrix, store = make_manager(tmp_path)
    real_post_top_level = matrix.post_top_level

    async def slow_post_top_level(text: str, room_id: str | None = None, as_user: bool = False):
        await asyncio.sleep(0.01)
        return await real_post_top_level(text, room_id=room_id, as_user=as_user)

    matrix.post_top_level = slow_post_top_level
    history = [{"role": "user", "content": "Same"}]

    first, second = await asyncio.gather(
        manager.web_mirror.start_web_mirror("!room", history, "conv"),
        manager.web_mirror.start_web_mirror("!room", history, "conv"),
    )

    assert first[0] == second[0]
    assert matrix.user_posts == ["Same"]


@pytest.mark.asyncio
async def test_next_start_waits_for_finish_to_post_its_tool_lines(tmp_path) -> None:
    manager, _, matrix, store = make_manager(tmp_path)
    real_post_in_thread = matrix.post_in_thread

    async def slow_tool_lines(thread_root: str, text: str, room_id=None, as_user=False) -> str:
        if text.startswith("🔧"):
            await asyncio.sleep(0.05)
        return await real_post_in_thread(thread_root, text, room_id=room_id, as_user=as_user)

    matrix.post_in_thread = slow_tool_lines
    mirror = manager.web_mirror
    prompt = {"role": "user", "content": "a"}
    root, event = await mirror.start_web_mirror("!room", [prompt], "conv")
    calls = [
        {"id": f"c{n}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
        for n in (1, 2)
    ]
    reply = {"role": "assistant", "content": "", "tool_calls": calls}
    results = [{"role": "tool", "tool_call_id": f"c{n}", "content": "x"} for n in (1, 2)]
    follow_up = [prompt, reply, *results, {"role": "user", "content": "b"}]

    await asyncio.gather(
        mirror.finish_web_mirror("!room", root, event, [prompt], reply),
        mirror.start_web_mirror("!room", follow_up, "conv"),
    )

    texts = matrix.texts(root)
    assert texts.index("🔧 read_file · {}") < texts.index("b")
    assert store.browser_snapshot("!room", root) == follow_up
