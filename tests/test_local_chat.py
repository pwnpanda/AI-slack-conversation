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
