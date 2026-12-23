from dataclasses import dataclass, field

import pytest

from slackbot.codex_route import CodexRoute
from slackbot.registry import Registry
from slackbot.reply_router import ReplyRouter
from slackbot.supervisor import Supervisor


@dataclass
class FakeMatrix:
    thread_posts: list[tuple[str, str]] = field(default_factory=list)
    reacts: list[tuple[str, str]] = field(default_factory=list)

    def room_for_agent(self, agent):
        return f"!{agent}:server"

    async def post_top_level(self, text, room_id=None):
        return "$top.1"

    async def post_in_thread(self, thread_root, text, room_id=None):
        self.thread_posts.append((thread_root, text))
        return "$thr.1"

    async def edit_top_level(self, ts, text, room_id=None):
        pass

    async def react(self, ts, emoji, room_id=None):
        self.reacts.append((ts, emoji))


class _NoopActuator:
    async def deliver(self, *a, **kw):
        pass


@pytest.fixture
def reg(tmp_db_path: str):
    r = Registry(tmp_db_path)
    r.open()
    yield r
    r.close()


@pytest.mark.asyncio
async def test_reply_enqueues_into_worker(reg: Registry) -> None:
    reg.upsert_session("s1", "/x", "main", "3", agent="claude", matrix_room_id="!claude:server")
    reg.set_name("s1", "p")
    reg.set_matrix_thread_root("s1", "$TOP1:server")
    matrix = FakeMatrix()
    sup = Supervisor(reg=reg, matrix=matrix, actuator=_NoopActuator())
    router = ReplyRouter(reg=reg, supervisor=sup, matrix=matrix)
    await router.on_reply(
        room_id="!claude:server",
        thread_root="$TOP1:server",
        text="do X",
        msg_ts="$MSG1:server",
    )
    worker = sup._workers["s1"]
    assert worker._queue.qsize() == 1
    # No upfront rejection: the actuator is the ground truth for delivery
    # failure; the worker handles that path and reacts ⚠️ on failure.
    assert matrix.thread_posts == []
    assert matrix.reacts == []
    await sup.shutdown()


@pytest.mark.asyncio
async def test_reply_for_unknown_thread_ignored(reg: Registry) -> None:
    matrix = FakeMatrix()
    sup = Supervisor(reg=reg, matrix=matrix, actuator=_NoopActuator())
    router = ReplyRouter(reg=reg, supervisor=sup, matrix=matrix)
    await router.on_reply(
        room_id="!claude:server",
        thread_root="$UNKNOWN:server",
        text="x",
        msg_ts="$MSG1:server",
    )
    assert matrix.thread_posts == []
    assert matrix.reacts == []
    await sup.shutdown()


@pytest.mark.asyncio
async def test_codex_reply_refreshes_route_from_tui_process(reg: Registry) -> None:
    reg.upsert_session(
        "s1",
        "/x",
        "main",
        "3",
        agent="codex",
        matrix_room_id="!codex:server",
        cc_pid=100,
        transcript_path="/x/rollout.jsonl",
    )
    reg.set_name("s1", "p")
    reg.set_matrix_thread_root("s1", "$TOP1:server")
    matrix = FakeMatrix()
    sup = Supervisor(reg=reg, matrix=matrix, actuator=_NoopActuator())
    route = CodexRoute(zellij_session="main", zellij_pane_id="11", pid=200)
    router = ReplyRouter(
        reg=reg,
        supervisor=sup,
        matrix=matrix,
        codex_route_resolver=lambda _sid, _cwd, _tx: route,
    )

    await router.on_reply(
        room_id="!codex:server",
        thread_root="$TOP1:server",
        text="do X",
        msg_ts="$MSG1:server",
    )

    sess = reg.get_session("s1")
    assert sess is not None
    assert (sess.zellij_session, sess.zellij_pane_id, sess.cc_pid) == ("main", "11", 200)
    await sup.shutdown()


@pytest.mark.asyncio
async def test_pending_codex_reply_keeps_launcher_pane(reg: Registry) -> None:
    reg.upsert_session("s1", "/x", "ai", "24", agent="codex", matrix_room_id="!codex:server")
    reg.set_name("s1", "codex-x")
    reg.set_matrix_thread_root("s1", "$TOP1:server")
    reg.set_status("s1", "pending")
    matrix = FakeMatrix()
    sup = Supervisor(reg=reg, matrix=matrix, actuator=_NoopActuator())
    router = ReplyRouter(
        reg=reg,
        supervisor=sup,
        matrix=matrix,
        codex_route_resolver=lambda _sid, _cwd, _tx: None,
    )

    await router.on_reply("!codex:server", "$TOP1:server", "start", "$MSG1:server")

    sess = reg.get_session("s1")
    assert sess is not None
    assert (sess.zellij_session, sess.zellij_pane_id) == ("ai", "24")
    assert sup._workers["s1"]._queue.qsize() == 1
    await sup.shutdown()


@pytest.mark.asyncio
async def test_codex_reply_clears_ambiguous_route(reg: Registry) -> None:
    reg.upsert_session(
        "s1",
        "/x",
        "main",
        "3",
        agent="codex",
        matrix_room_id="!codex:server",
        cc_pid=100,
    )
    reg.set_name("s1", "p")
    reg.set_matrix_thread_root("s1", "$TOP1:server")
    matrix = FakeMatrix()
    sup = Supervisor(reg=reg, matrix=matrix, actuator=_NoopActuator())
    router = ReplyRouter(
        reg=reg,
        supervisor=sup,
        matrix=matrix,
        codex_route_resolver=lambda _sid, _cwd, _tx: None,
    )

    await router.on_reply(
        room_id="!codex:server",
        thread_root="$TOP1:server",
        text="do X",
        msg_ts="$MSG1:server",
    )

    sess = reg.get_session("s1")
    assert sess is not None
    assert (sess.zellij_session, sess.zellij_pane_id, sess.cc_pid) == (None, None, None)
    await sup.shutdown()


@pytest.mark.asyncio
async def test_idle_session_reply_is_not_rejected_upfront(reg: Registry) -> None:
    """An idle CC session (no hook events for ages) used to be falsely
    rejected by the old upfront liveness check. Now the worker + actuator
    decide; if the pane still works, the reply is delivered."""
    reg.upsert_session("s1", "/x", "main", "3", agent="claude", matrix_room_id="!claude:server")
    reg.set_name("s1", "p")
    reg.set_matrix_thread_root("s1", "$TOP1:server")
    # Age last_event_at well past any historical "recent activity" window.
    reg._c().execute("UPDATE sessions SET last_event_at = 0 WHERE cc_session_id = 's1'")
    matrix = FakeMatrix()
    sup = Supervisor(reg=reg, matrix=matrix, actuator=_NoopActuator())
    router = ReplyRouter(reg=reg, supervisor=sup, matrix=matrix)
    await router.on_reply(
        room_id="!claude:server",
        thread_root="$TOP1:server",
        text="hi",
        msg_ts="$MSG1:server",
    )
    assert matrix.thread_posts == []
    assert matrix.reacts == []
    worker = sup._workers["s1"]
    assert worker._queue.qsize() == 1
    await sup.shutdown()
