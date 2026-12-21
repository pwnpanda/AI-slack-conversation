import asyncio
import contextlib

import pytest

from slackbot.local_chat_store import LocalChatStore
from slackbot.local_tool_output import PART_CHARS, RESULT_LIMIT
from tests.local_llm_fakes import (
    ROBIN,
    STOPPED,
    WAIT_SECONDS,
    FakeLlama,
    Turn,
    ask_call,
    assert_every_call_answered_once,
    auto_call,
    finish,
    make_manager,
    tool_messages,
)


@pytest.mark.asyncio
async def test_auto_tool_runs_and_result_goes_back(tmp_path) -> None:
    llama = FakeLlama(
        turns=[Turn("Looking.", [auto_call("c1")])], tool_output="127.0.0.1 localhost"
    )
    manager, _, matrix, store = make_manager(tmp_path, llama)

    await manager.start("!room", "$root", "Read hosts")

    assert llama.ran == [auto_call("c1")]
    assert len(llama.requests) == 2
    assert llama.requests[1][-2]["tool_calls"][0]["id"] == "c1"
    assert llama.requests[1][-1] == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": "127.0.0.1 localhost",
    }
    assert '🔧 read_file · {"path":"/etc/hosts"}' in matrix.texts()
    assert "```\n127.0.0.1 localhost\n```" in matrix.texts()
    assert store.load("!room", "$root").messages[-1] == {
        "role": "assistant",
        "content": "Hello there",
    }
    assert_every_call_answered_once(store)


@pytest.mark.asyncio
async def test_ask_tool_waits_for_y(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [ask_call("c1")])])
    manager, _, matrix, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Update", ROBIN))
    await matrix.wait_post("🔐")
    pending = store.pending_approval("!room", "$root")
    assert pending is not None
    assert pending["tool_call_id"] == "c1"
    assert pending["name"] == "wsl_sudo_ask"
    assert pending["arguments"] == ask_call("c1").arguments
    assert llama.ran == []

    await manager.reply("!room", "$root", " Yes ", ROBIN)
    await finish(task)

    assert llama.ran == [ask_call("c1")]
    assert tool_messages(store) == {"c1": "tool output"}
    assert store.pending_approval("!room", "$root") is None
    assert_every_call_answered_once(store)


@pytest.mark.asyncio
async def test_no_post_tools_without_y(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [ask_call("c1")])])
    manager, _, matrix, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Update", ROBIN))
    await matrix.wait_post("🔐")
    for _ in range(20):
        await asyncio.sleep(0)
    assert llama.ran == []

    await manager.reply("!room", "$root", "N", ROBIN)
    await finish(task)

    assert llama.ran == []
    assert tool_messages(store) == {"c1": STOPPED}


@pytest.mark.asyncio
async def test_n_declines_and_stops_round(tmp_path) -> None:
    calls = [auto_call("c1"), ask_call("c2"), auto_call("c3", "/etc/passwd")]
    llama = FakeLlama(turns=[Turn("", calls)])
    manager, _, matrix, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐")
    await manager.reply("!room", "$root", "n", ROBIN)
    await finish(task)

    assert llama.ran == [auto_call("c1")]
    assert tool_messages(store) == {"c1": "tool output", "c2": STOPPED, "c3": STOPPED}
    assert len(llama.requests) == 2
    assert llama.requests[1][-1] == {"role": "tool", "tool_call_id": "c3", "content": STOPPED}
    assert f"🚫 wsl_sudo_ask · {STOPPED}" in matrix.texts()
    assert_every_call_answered_once(store)


@pytest.mark.asyncio
async def test_other_text_declines_then_becomes_message(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [ask_call("c1"), auto_call("c2")])])
    manager, _, matrix, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐")
    await manager.reply("!room", "$root", "no, use the sandbox instead", ROBIN)
    await finish(task)

    assert llama.ran == []
    assert len(llama.requests) == 2
    assert [m["role"] for m in llama.requests[1]] == ["user", "assistant", "tool", "tool", "user"]
    assert llama.requests[1][-1]["content"] == "no, use the sandbox instead"
    assert tool_messages(store) == {"c1": STOPPED, "c2": STOPPED}
    assert_every_call_answered_once(store)


@pytest.mark.asyncio
async def test_non_approver_cannot_approve(tmp_path, caplog) -> None:
    llama = FakeLlama(turns=[Turn("", [ask_call("c1")])])
    manager, _, matrix, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐")
    posts_before = len(matrix.posts)
    await manager.reply("!room", "$root", "y", "@mallory:example.org")
    await manager.reply("!room", "$root", "run it anyway", "@mallory:example.org")

    assert llama.ran == []
    assert len(matrix.posts) == posts_before
    assert len(llama.requests) == 1
    assert store.pending_approval("!room", "$root") is not None
    assert "@mallory:example.org" in caplog.text

    await manager.reply("!room", "$root", "n", ROBIN)
    await finish(task)
    assert llama.ran == []


@pytest.mark.asyncio
async def test_round_limit_40(tmp_path) -> None:
    llama = FakeLlama(default_turn=Turn("", [auto_call("again")]))
    manager, _, matrix, store = make_manager(tmp_path, llama)

    await manager.start("!room", "$root", "Loop forever")

    assert len(llama.ran) == 40
    assert len(llama.requests) == 40
    assert matrix.texts()[-1] == "⚠️ stopped after 40 tool rounds"
    assert len(tool_messages(store)) == 1  # every round reuses the id "again"
    messages = store.load("!room", "$root").messages
    assert sum(1 for m in messages if m["role"] == "tool") == 40


@pytest.mark.asyncio
async def test_restart_cancels_pending(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [ask_call("c1")])])
    manager, _, matrix, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")
    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐")
    task.cancel()  # the bot process goes away while waiting
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert store.pending_approval("!room", "$root") is not None

    restarted, llama2, matrix2, store2 = make_manager(tmp_path)
    await restarted.cancel_stale_approvals()

    assert matrix2.texts() == ["🔐 approval cancelled (bot restarted); nothing was run"]
    assert store2.pending_approval("!room", "$root") is None

    await restarted.reply("!room", "$root", "y", ROBIN)

    assert llama.ran == []
    assert llama2.ran == []


@pytest.mark.asyncio
async def test_late_y_after_restart_without_cleanup_runs_nothing(tmp_path) -> None:
    store = LocalChatStore(str(tmp_path))
    store.create("!room", "$root")
    store.save_pending_approval(
        "!room",
        "$root",
        {"tool_call_id": "c1", "name": "wsl_sudo_ask", "arguments": "{}"},
    )
    manager, llama, matrix, _ = make_manager(tmp_path)

    await manager.reply("!room", "$root", "y", ROBIN)

    assert llama.ran == []
    assert llama.requests == []
    assert matrix.texts() == ["🔐 approval cancelled (bot restarted); nothing was run"]
    assert store.pending_approval("!room", "$root") is None

    # Nothing waits and no turn runs: a second "y" is an ordinary message, not an approval.
    await manager.reply("!room", "$root", "y", ROBIN)

    assert llama.ran == []
    assert llama.requests[0][-1] == {"role": "user", "content": "y"}


@pytest.mark.asyncio
async def test_other_text_after_restart_becomes_message(tmp_path) -> None:
    store = LocalChatStore(str(tmp_path))
    store.create("!room", "$root")
    store.save_pending_approval("!room", "$root", {"tool_call_id": "c1", "name": "x"})
    manager, llama, matrix, _ = make_manager(tmp_path)

    await manager.reply("!room", "$root", "What happened?", ROBIN)

    assert matrix.texts()[0] == "🔐 approval cancelled (bot restarted); nothing was run"
    assert llama.requests[0][-1] == {"role": "user", "content": "What happened?"}


@pytest.mark.asyncio
async def test_other_threads_not_blocked_while_waiting(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [ask_call("c1")])])
    manager, _, matrix, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")
    store.create("!room", "$other")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐")
    async with asyncio.timeout(WAIT_SECONDS):
        await manager.reply("!room", "$other", "Hi", ROBIN)

    assert store.load("!room", "$other").messages[-1]["content"] == "Hello there"
    assert not task.done()

    await manager.reply("!room", "$root", "n", ROBIN)
    await finish(task)


@pytest.mark.asyncio
async def test_delete_cancels_pending(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [ask_call("c1")])])
    manager, _, matrix, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐")
    posts_before = len(matrix.posts)
    manager.delete("!room", "$root")
    await finish(task)

    assert manager.is_conversation("!room", "$root") is False
    assert store.pending_approvals() == []
    assert len(matrix.posts) == posts_before
    assert llama.ran == []
    assert len(llama.requests) == 1


@pytest.mark.asyncio
async def test_browser_takeover_cancels_pending_and_stores_nothing_more(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [auto_call("c1"), ask_call("c2"), auto_call("c3")])])
    manager, _, matrix, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐")
    manager.browser_takeover("!room", "$root", "browser continued")
    await finish(task)

    assert llama.ran == [auto_call("c1")]
    # The browser's history replaces the rest; the loop adds nothing after the takeover.
    assert tool_messages(store) == {"c1": "tool output"}
    assert "🔐 approval cancelled (browser continued); nothing was run" in matrix.texts()
    assert store.pending_approval("!room", "$root") is None
    assert len(llama.requests) == 1


@pytest.mark.asyncio
async def test_browser_takeover_clears_stale_pending(tmp_path) -> None:
    manager, llama, matrix, store = make_manager(tmp_path)
    store.create("!room", "$root")
    store.save_pending_approval("!room", "$root", {"tool_call_id": "c1", "name": "x"})

    manager.browser_takeover("!room", "$root", "browser continued")
    await matrix.wait_post("🔐 approval cancelled (browser continued)")

    assert store.pending_approval("!room", "$root") is None
    await manager.shutdown()


@pytest.mark.asyncio
async def test_new_text_stops_running_loop_after_call_in_flight(tmp_path) -> None:
    gate = asyncio.Event()
    llama = FakeLlama(turns=[Turn("", [auto_call("c1"), auto_call("c2")])], tool_gate=gate)
    manager, _, _, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")

    first = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    async with asyncio.timeout(WAIT_SECONDS):
        await llama.tool_started.wait()
    second = asyncio.create_task(manager.reply("!room", "$root", "Stop that", ROBIN))
    await asyncio.sleep(0)
    gate.set()
    await finish(first)
    await finish(second)

    assert llama.ran == [auto_call("c1")]
    assert tool_messages(store) == {"c1": "tool output", "c2": "not run: cancelled (new message)"}
    assert len(llama.requests) == 2
    assert llama.requests[1][-1] == {"role": "user", "content": "Stop that"}
    assert_every_call_answered_once(store)


@pytest.mark.asyncio
async def test_tool_error_is_shown_and_given_to_model(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [auto_call("c1")])], tool_error=RuntimeError("bad reply"))
    manager, _, matrix, store = make_manager(tmp_path, llama)

    await manager.start("!room", "$root", "Read")

    assert tool_messages(store) == {"c1": "tool error: bad reply"}
    assert "❌ tool error\n```\ntool error: bad reply\n```" in matrix.texts()
    assert len(llama.requests) == 2


@pytest.mark.asyncio
async def test_long_tool_result_is_split_for_the_model(tmp_path) -> None:
    output = "x" * 30_000
    llama = FakeLlama(turns=[Turn("", [auto_call("c1")])], tool_output=output)
    manager, _, matrix, store = make_manager(tmp_path, llama)

    await manager.start("!room", "$root", "Read")

    shown = next(text for text in matrix.texts() if text.startswith("```"))
    assert len(shown) < 3_600
    assert "… [26500 chars cut]" in shown
    stored = tool_messages(store)["c1"]
    assert len(stored) <= RESULT_LIMIT
    assert stored.startswith("x" * PART_CHARS)
    assert "read_file" in stored
    (saved,) = list((tmp_path / "tool-output").iterdir())
    assert "".join(path.read_text() for path in sorted(saved.iterdir())) == output


def _hold_posts(matrix, prefix: str):
    """Make Matrix posts starting with ``prefix`` wait until the returned event is set."""
    posting = asyncio.Event()
    release = asyncio.Event()
    original = matrix.post_in_thread

    async def held_post(thread_root, text, room_id=None, as_user=False):
        if text.startswith(prefix):
            posting.set()
            await release.wait()
        return await original(thread_root, text, room_id=room_id, as_user=as_user)

    matrix.post_in_thread = held_post
    return posting, release


@pytest.mark.asyncio
async def test_y_sent_while_request_is_being_posted_never_runs(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [ask_call("c1")])])
    manager, _, matrix, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")
    posting, release = _hold_posts(matrix, "🔐 approval needed")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    async with asyncio.timeout(WAIT_SECONDS):
        await posting.wait()
    async with asyncio.timeout(WAIT_SECONDS):
        await manager.reply("!room", "$root", "y", ROBIN)
    release.set()
    await matrix.wait_post("🔐 approval needed")

    assert llama.ran == []
    assert len(llama.requests) == 1
    assert not task.done()

    await manager.reply("!room", "$root", "n", ROBIN)
    await finish(task)
    assert llama.ran == []


@pytest.mark.asyncio
async def test_new_text_while_request_is_being_posted_cancels_it(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [ask_call("c1")])])
    manager, _, matrix, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")
    posting, release = _hold_posts(matrix, "🔐 approval needed")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    async with asyncio.timeout(WAIT_SECONDS):
        await posting.wait()
    second = asyncio.create_task(manager.reply("!room", "$root", "Never mind", ROBIN))
    await asyncio.sleep(0)
    release.set()
    await finish(task)
    await finish(second)

    assert llama.ran == []
    assert tool_messages(store) == {"c1": "not run: cancelled (new message)"}
    assert llama.requests[-1][-1] == {"role": "user", "content": "Never mind"}
    assert store.pending_approval("!room", "$root") is None


@pytest.mark.asyncio
async def test_double_y_second_is_ignored(tmp_path) -> None:
    calls = [ask_call("c1"), ask_call("c2", "reboot")]
    llama = FakeLlama(turns=[Turn("", calls)])
    manager, _, matrix, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐 approval needed")
    posting, release = _hold_posts(matrix, "🔐 approval needed")
    await manager.reply("!room", "$root", "y", ROBIN)
    async with asyncio.timeout(WAIT_SECONDS):
        await posting.wait()  # the request for c2 is on its way
    async with asyncio.timeout(WAIT_SECONDS):
        await manager.reply("!room", "$root", "y", ROBIN)  # meant for c1, sent twice
    release.set()
    await matrix.wait_post("🔐 approval needed", count=2)

    assert "🔐 nothing is waiting for approval" in matrix.texts()
    assert llama.ran == [ask_call("c1")]
    assert not task.done()

    await manager.reply("!room", "$root", "n", ROBIN)
    await finish(task)
    assert llama.ran == [ask_call("c1")]
    assert tool_messages(store) == {"c1": "tool output", "c2": STOPPED}
    assert len(llama.requests) == 2


@pytest.mark.asyncio
async def test_approval_word_with_nothing_waiting_does_not_stop_running_loop(tmp_path) -> None:
    gate = asyncio.Event()
    llama = FakeLlama(turns=[Turn("", [auto_call("c1")])], tool_gate=gate)
    manager, _, matrix, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    async with asyncio.timeout(WAIT_SECONDS):
        await llama.tool_started.wait()
    async with asyncio.timeout(WAIT_SECONDS):
        await manager.reply("!room", "$root", "Yes", ROBIN)
    gate.set()
    await finish(task)

    assert matrix.texts().count("🔐 nothing is waiting for approval") == 1
    assert tool_messages(store) == {"c1": "tool output"}
    assert len(llama.requests) == 2
    assert all(m["content"] != "Yes" for m in store.load("!room", "$root").messages)


@pytest.mark.asyncio
async def test_matrix_failure_mid_round_answers_every_call(tmp_path) -> None:
    calls = [auto_call("c1"), ask_call("c2"), auto_call("c3")]
    llama = FakeLlama(turns=[Turn("", calls)])
    manager, _, matrix, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")
    original = matrix.post_in_thread

    async def failing(thread_root, text, room_id=None, as_user=False):
        if text.startswith("🔐") or text.startswith("```"):
            raise RuntimeError("matrix send failed")
        return await original(thread_root, text, room_id=room_id, as_user=as_user)

    matrix.post_in_thread = failing
    with pytest.raises(RuntimeError, match="matrix send failed"):
        await manager.reply("!room", "$root", "Go", ROBIN)

    results = tool_messages(store)
    assert results["c1"] == "tool output"  # display failed, the real result is kept
    assert results["c2"].startswith("not run: interrupted (")
    assert results["c3"].startswith("not run: interrupted (")
    assert store.pending_approval("!room", "$root") is None
    assert llama.ran == [auto_call("c1")]
    assert_every_call_answered_once(store)


@pytest.mark.asyncio
async def test_cancelled_during_run_tool_answers_every_call(tmp_path) -> None:
    gate = asyncio.Event()
    llama = FakeLlama(turns=[Turn("", [auto_call("c1"), auto_call("c2")])], tool_gate=gate)
    manager, _, _, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")

    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    async with asyncio.timeout(WAIT_SECONDS):
        await llama.tool_started.wait()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert task.cancelled()
    assert tool_messages(store) == {
        "c1": "interrupted; may have run (CancelledError())",
        "c2": "not run: interrupted (CancelledError())",
    }
    assert_every_call_answered_once(store)


@pytest.mark.asyncio
async def test_delete_prunes_thread_state(tmp_path) -> None:
    manager, _, _, store = make_manager(tmp_path)
    await manager.start("!room", "$root", "Hi")

    manager.delete("!room", "$root")

    assert manager._tools._locks == {}
    assert manager._tools._waiters == {}
    assert manager._tools._runs == {}


@pytest.mark.asyncio
async def test_cancel_while_showing_result_keeps_real_result(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("", [ask_call("c1"), auto_call("c2")])])
    manager, _, matrix, store = make_manager(tmp_path, llama)
    store.create("!room", "$root")
    task = asyncio.create_task(manager.reply("!room", "$root", "Go", ROBIN))
    await matrix.wait_post("🔐 approval needed")
    posting, _ = _hold_posts(matrix, "```")

    await manager.reply("!room", "$root", "y", ROBIN)
    async with asyncio.timeout(WAIT_SECONDS):
        await posting.wait()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert llama.ran == [ask_call("c1")]
    assert tool_messages(store) == {
        "c1": "tool output",
        "c2": "not run: interrupted (CancelledError())",
    }
    assert_every_call_answered_once(store)


@pytest.mark.asyncio
async def test_turn_answers_tool_calls_abandoned_in_browser(tmp_path) -> None:
    manager, llama, _, store = make_manager(tmp_path)
    abandoned = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "b1", "function": {"name": "read_file", "arguments": "{}"}}],
    }
    store.replace_messages("!room", "$root", [{"role": "user", "content": "hi"}, abandoned])

    await manager.reply("!room", "$root", "next", ROBIN)

    sent = llama.requests[0]
    assert sent[2:] == [
        {"role": "tool", "tool_call_id": "b1", "content": "not run: round was abandoned"},
        {"role": "user", "content": "next"},
    ]


async def _browser_turn(manager, history, answer: str, root: str | None = None) -> str:
    mirror = manager.web_mirror
    thread_root, event = await mirror.start_web_mirror("!room", history, "conv")
    assert root is None or thread_root == root
    await mirror.finish_web_mirror(
        "!room", thread_root, event, history, {"role": "assistant", "content": answer}
    )
    return thread_root


@pytest.mark.asyncio
async def test_matrix_tool_finishing_after_browser_takeover_writes_nothing(tmp_path) -> None:
    gate = asyncio.Event()
    llama = FakeLlama(turns=[Turn("", [auto_call("c1"), auto_call("c2")])], tool_gate=gate)
    manager, _, _, store = make_manager(tmp_path, llama)
    prompt = {"role": "user", "content": "hi"}
    root = await _browser_turn(manager, [prompt], "a")
    task = asyncio.create_task(manager.reply("!room", root, "Go", ROBIN))
    async with asyncio.timeout(WAIT_SECONDS):
        await llama.tool_started.wait()

    browser = [prompt, {"role": "assistant", "content": "a"}, {"role": "user", "content": "b"}]
    await _browser_turn(manager, browser, "c", root)
    gate.set()
    await finish(task)

    snapshot = [*browser, {"role": "assistant", "content": "c"}]
    assert store.load("!room", root).messages == snapshot
    assert store.browser_snapshot("!room", root) == snapshot
    assert llama.ran == [auto_call("c1")]


@pytest.mark.asyncio
async def test_matrix_stream_is_stopped_by_browser_takeover(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("late", [auto_call("c1")])], stream_gate=asyncio.Event())
    manager, _, matrix, store = make_manager(tmp_path, llama)
    prompt = {"role": "user", "content": "hi"}
    root = await _browser_turn(manager, [prompt], "a")
    task = asyncio.create_task(manager.reply("!room", root, "Go", ROBIN))
    async with asyncio.timeout(WAIT_SECONDS):
        await llama.stream_started.wait()

    browser = [prompt, {"role": "assistant", "content": "a"}, {"role": "user", "content": "b"}]
    mirror = manager.web_mirror
    _, event = await mirror.start_web_mirror("!room", browser, "conv")
    await finish(task)

    assert llama.stream_cancelled is True
    assert llama.ran == []
    assert store.load("!room", root).messages == browser
    await mirror.finish_web_mirror(
        "!room", root, event, browser, {"role": "assistant", "content": "c"}
    )
    assert store.load("!room", root).messages == [*browser, {"role": "assistant", "content": "c"}]
    assert any(text.startswith("⏹ stopped") for _, text, _ in matrix.edits)


@pytest.mark.asyncio
async def test_matrix_turn_started_during_browser_stream_is_detached_by_finish(tmp_path) -> None:
    gate = asyncio.Event()
    llama = FakeLlama(turns=[Turn("", [auto_call("c1")])], tool_gate=gate)
    manager, _, _, store = make_manager(tmp_path, llama)
    prompt = {"role": "user", "content": "hi"}
    mirror = manager.web_mirror
    root, event = await mirror.start_web_mirror("!room", [prompt], "conv")
    task = asyncio.create_task(manager.reply("!room", root, "Go", ROBIN))
    async with asyncio.timeout(WAIT_SECONDS):
        await llama.tool_started.wait()

    await mirror.finish_web_mirror(
        "!room", root, event, [prompt], {"role": "assistant", "content": "a"}
    )
    gate.set()
    await finish(task)

    assert store.load("!room", root).messages == [prompt, {"role": "assistant", "content": "a"}]


@pytest.mark.asyncio
async def test_yes_with_no_loop_running_is_a_new_turn(tmp_path) -> None:
    manager, llama, matrix, store = make_manager(tmp_path)
    await manager.start("!room", "$root", "Shall I go on?")

    await manager.reply("!room", "$root", "yes", ROBIN)

    assert llama.requests[-1][-1] == {"role": "user", "content": "yes"}
    assert "🔐 nothing is waiting for approval" not in matrix.texts()
    assert store.load("!room", "$root").messages[-1] == {
        "role": "assistant",
        "content": "Hello there",
    }


@pytest.mark.asyncio
async def test_non_approver_message_never_starts_a_turn(tmp_path, caplog) -> None:
    manager, llama, matrix, store = make_manager(tmp_path)
    store.create("!room", "$root")

    await manager.reply("!room", "$root", "run nmap on the LAN", "@mallory:example.org")
    await manager.reply("!room", "$root", "yes", "@mallory:example.org")

    assert llama.requests == []
    assert matrix.posts == []
    assert store.load("!room", "$root").messages == []
    assert "@mallory:example.org" in caplog.text


@pytest.mark.asyncio
async def test_stream_error_event_is_shown_and_not_stored(tmp_path) -> None:
    llama = FakeLlama(turns=[Turn("par", error="context size exceeded")])
    manager, _, matrix, store = make_manager(tmp_path, llama)

    await manager.start("!room", "$root", "Hi")

    assert matrix.edits[-1][1] == "❌ Local model request failed: context size exceeded"
    assert store.load("!room", "$root").messages == [{"role": "user", "content": "Hi"}]
