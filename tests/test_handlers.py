import asyncio
import json
import os
from dataclasses import dataclass, field

import pytest

from slackbot.codex_route import CodexRoute
from slackbot.events import top_level_text
from slackbot.handlers import EventHandlers
from slackbot.registry import Registry
from slackbot.supervisor import Supervisor


@dataclass
class FakeMatrixIO:
    top_level_posts: list[str] = field(default_factory=list)
    top_level_rooms: list[str | None] = field(default_factory=list)
    thread_posts: list[tuple[str, str]] = field(default_factory=list)
    thread_rooms: list[str | None] = field(default_factory=list)
    edits: list[tuple[str, str]] = field(default_factory=list)
    edit_rooms: list[str | None] = field(default_factory=list)
    reacts: list[tuple[str, str]] = field(default_factory=list)
    _seq: int = 0

    def room_for_agent(self, agent: str) -> str:
        return f"!{agent}:server"

    def has_user_client(self) -> bool:
        return False

    async def post_top_level(
        self, text: str, room_id: str | None = None, as_user: bool = False
    ) -> str:
        self.top_level_posts.append(text)
        self.top_level_rooms.append(room_id)
        self._seq += 1
        return f"$top.{self._seq}"

    async def post_in_thread(
        self, thread_root: str, text: str, room_id: str | None = None, as_user: bool = False
    ) -> str:
        self.thread_posts.append((thread_root, text))
        self.thread_rooms.append(room_id)
        self._seq += 1
        return f"$thr.{self._seq}"

    async def edit_top_level(self, ts: str, text: str, room_id: str | None = None) -> None:
        self.edits.append((ts, text))
        self.edit_rooms.append(room_id)

    async def react(self, ts: str, emoji: str, room_id: str | None = None) -> None:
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


@pytest.fixture
def shared_matrix():
    return FakeMatrixIO()


@pytest.fixture
def sup(reg: Registry, shared_matrix: FakeMatrixIO):
    return Supervisor(reg=reg, matrix=shared_matrix, actuator=_NoopActuator())


def _start(sid: str = "s1", cwd: str = "/x", pane: str = "0", agent: str = "claude") -> dict:
    return {
        "kind": "start",
        "session_id": sid,
        "cwd": cwd,
        "zellij_session": "main",
        "zellij_pane_id": pane,
        "agent": agent,
        "resumed": False,
    }


@pytest.mark.asyncio
async def test_claude_start_creates_row(reg: Registry, sup: Supervisor) -> None:
    matrix = FakeMatrixIO()
    h = EventHandlers(reg, sup, matrix)
    await h.handle(_start())
    sess = reg.get_session("s1")
    assert sess is not None
    assert sess.agent == "claude"
    assert sess.name is None  # not auto-registered for claude
    await sup.shutdown()


@pytest.mark.asyncio
async def test_codex_start_auto_registers(reg: Registry, sup: Supervisor) -> None:
    matrix = FakeMatrixIO()
    route = CodexRoute(zellij_session="main", zellij_pane_id="11", pid=200)
    h = EventHandlers(reg, sup, matrix, codex_route_resolver=lambda _sid, _cwd, _tx: route)
    await h.handle(_start(agent="codex"))
    sess = reg.get_session("s1")
    assert sess is not None
    assert sess.agent == "codex"
    assert sess.name is not None
    assert sess.name.startswith("codex-")
    assert len(matrix.top_level_posts) == 1
    await sup.shutdown()


@pytest.mark.asyncio
async def test_codex_prestart_creates_visible_thread_before_hook(
    reg: Registry, sup: Supervisor
) -> None:
    matrix = FakeMatrixIO()
    h = EventHandlers(reg, sup, matrix, codex_route_resolver=lambda _sid, _cwd, _tx: None)
    prestart = _start(sid="codex-1", pane="24", agent="codex") | {"kind": "prestart"}

    await h.handle(prestart)

    sess = reg.get_session("codex-1")
    assert sess is not None
    assert sess.matrix_thread_root == "$top.1"
    assert sess.zellij_pane_id == "24"
    assert len(matrix.top_level_posts) == 1
    assert matrix.thread_posts == [("$top.1", "Codex session ready. Reply here to start.")]

    await h.handle(prestart)
    assert len(matrix.top_level_posts) == 1
    assert len(matrix.thread_posts) == 1

    await h.handle(_start(sid="codex-1", pane="24", agent="codex"))
    sess = reg.get_session("codex-1")
    assert sess is not None
    assert (sess.zellij_session, sess.zellij_pane_id) == ("main", "24")
    assert sess.status == "active"
    assert len(matrix.top_level_posts) == 1
    assert len(matrix.thread_posts) == 1
    await sup.shutdown()


@pytest.mark.asyncio
async def test_codex_prestart_does_not_reuse_previous_pane_thread(
    reg: Registry, sup: Supervisor
) -> None:
    matrix = FakeMatrixIO()
    reg.upsert_session(
        "old", "/x", "main", "24", agent="codex", matrix_room_id="!codex:server", cc_pid=99999999
    )
    reg.set_name("old", "codex-old")
    reg.set_matrix_thread_root("old", "$old")
    h = EventHandlers(reg, sup, matrix, codex_route_resolver=lambda _sid, _cwd, _tx: None)

    await h.handle(_start(sid="new", pane="24", agent="codex") | {"kind": "prestart"})

    sess = reg.get_session("new")
    assert sess is not None
    assert sess.matrix_thread_root == "$top.1"
    assert len(matrix.top_level_posts) == 1
    await sup.shutdown()


@pytest.mark.asyncio
async def test_codex_hook_before_prestart_still_creates_thread_reply(
    reg: Registry, sup: Supervisor
) -> None:
    matrix = FakeMatrixIO()
    route = CodexRoute(zellij_session="main", zellij_pane_id="24", pid=200)
    h = EventHandlers(reg, sup, matrix, codex_route_resolver=lambda _sid, _cwd, _tx: route)
    await h.handle(_start(sid="codex-1", pane="24", agent="codex"))
    prestart = _start(sid="codex-1", pane="24", agent="codex") | {"kind": "prestart"}

    await h.handle(prestart)
    await h.handle(prestart)

    sess = reg.get_session("codex-1")
    assert sess is not None
    assert sess.status == "active"
    assert len(matrix.top_level_posts) == 1
    assert matrix.thread_posts == [("$top.1", "Codex session ready. Reply here to start.")]
    await sup.shutdown()


@pytest.mark.asyncio
async def test_unroutable_codex_start_does_not_create_thread(
    reg: Registry, sup: Supervisor
) -> None:
    matrix = FakeMatrixIO()
    h = EventHandlers(reg, sup, matrix, codex_route_resolver=lambda _sid, _cwd, _tx: None)

    await h.handle(_start(agent="codex"))

    sess = reg.get_session("s1")
    assert sess is not None
    assert sess.name is None
    assert matrix.top_level_posts == []
    await sup.shutdown()


@pytest.mark.asyncio
async def test_codex_start_uses_resolved_tui_route(reg: Registry, sup: Supervisor) -> None:
    matrix = FakeMatrixIO()
    route = CodexRoute(zellij_session="main", zellij_pane_id="11", pid=200)
    h = EventHandlers(reg, sup, matrix, codex_route_resolver=lambda _sid, _cwd, _tx: route)

    await h.handle(_start(agent="codex", pane="3") | {"cc_pid": 100})

    sess = reg.get_session("s1")
    assert sess is not None
    assert (sess.zellij_session, sess.zellij_pane_id, sess.cc_pid) == ("main", "11", 200)
    await sup.shutdown()


@pytest.mark.asyncio
async def test_ambiguous_codex_route_clears_shared_daemon_route(
    reg: Registry, sup: Supervisor
) -> None:
    matrix = FakeMatrixIO()
    reg.upsert_session("s1", "/x", "main", "3", agent="codex", cc_pid=100)
    h = EventHandlers(reg, sup, matrix, codex_route_resolver=lambda _sid, _cwd, _tx: None)

    await h.handle(
        {
            "kind": "prompt",
            "session_id": "s1",
            "agent": "codex",
            "text": "hello",
            "zellij_session": "main",
            "zellij_pane_id": "3",
            "cc_pid": 100,
        }
    )

    sess = reg.get_session("s1")
    assert sess is not None
    assert (sess.zellij_session, sess.zellij_pane_id, sess.cc_pid) == (None, None, None)
    await sup.shutdown()


@pytest.mark.asyncio
async def test_name_event_posts_top_level(reg: Registry, sup: Supervisor) -> None:
    matrix = FakeMatrixIO()
    h = EventHandlers(reg, sup, matrix)
    await h.handle(_start())
    await h.handle({"kind": "name", "session_id": "s1", "name": "myproj"})
    assert matrix.top_level_posts == ["🟢 Claude: myproj  ·  /x"]
    sess = reg.get_session("s1")
    assert sess is not None and sess.name == "myproj"
    assert sess.matrix_thread_root is not None
    await sup.shutdown()


@pytest.mark.asyncio
async def test_rename_edits_top_level(reg: Registry, sup: Supervisor) -> None:
    matrix = FakeMatrixIO()
    h = EventHandlers(reg, sup, matrix)
    await h.handle(_start())
    await h.handle({"kind": "name", "session_id": "s1", "name": "old"})
    matrix.edits.clear()
    await h.handle({"kind": "name", "session_id": "s1", "name": "new"})
    # rename when row already has a name flows through claim_name then re-posts divider
    # OR edits top level - either path acceptable, but rename should NOT post a second top-level
    assert len(matrix.top_level_posts) == 1
    sess = reg.get_session("s1")
    assert sess is not None and sess.name == "new"
    await sup.shutdown()


@pytest.mark.asyncio
async def test_end_event_marks_status_ended(reg: Registry, sup: Supervisor) -> None:
    matrix = FakeMatrixIO()
    h = EventHandlers(reg, sup, matrix)
    await h.handle(_start())
    await h.handle({"kind": "name", "session_id": "s1", "name": "myproj"})
    await h.handle({"kind": "end", "session_id": "s1", "reason": "done"})
    sess = reg.get_session("s1")
    assert sess is not None and sess.status == "ended"
    await sup.shutdown()


@pytest.mark.asyncio
async def test_resumed_start_edits_top_level_back_to_active(reg: Registry, sup: Supervisor) -> None:
    matrix = FakeMatrixIO()
    h = EventHandlers(reg, sup, matrix)
    await h.handle(_start())
    await h.handle({"kind": "name", "session_id": "s1", "name": "myproj"})
    await h.handle({"kind": "end", "session_id": "s1"})
    matrix.edits.clear()
    # resume: same sid SessionStart
    await h.handle(_start(pane="2"))
    # An active-emoji edit posted (existing prior row had name+thread, so the resume edits)
    assert any("🟢" in t for _, t in matrix.edits)
    await sup.shutdown()


@pytest.mark.asyncio
async def test_notification_enqueues_into_worker(
    reg: Registry, sup: Supervisor, shared_matrix: FakeMatrixIO
) -> None:
    # Handler and supervisor share the same matrix so we can observe worker posts.
    h = EventHandlers(reg, sup, shared_matrix)
    await h.handle(_start())
    await h.handle({"kind": "name", "session_id": "s1", "name": "myproj"})
    await h.handle({"kind": "notification", "session_id": "s1", "message": "needs input"})
    # Give worker a tick to drain
    await asyncio.sleep(0.05)
    # The notification message should have been posted into the thread
    assert any("needs input" in t for _, t in shared_matrix.thread_posts)
    await sup.shutdown()


@pytest.mark.asyncio
async def test_direct_prompt_and_response_mirror_without_transcript(
    reg: Registry, sup: Supervisor, shared_matrix: FakeMatrixIO
) -> None:
    route = CodexRoute(zellij_session="main", zellij_pane_id="11", pid=200)
    h = EventHandlers(
        reg,
        sup,
        shared_matrix,
        codex_route_resolver=lambda _sid, _cwd, _tx: route,
    )
    await h.handle(_start(agent="codex"))
    sess = reg.get_session("s1")
    assert sess is not None and sess.matrix_thread_root is not None

    await h.handle({"kind": "prompt", "session_id": "s1", "text": "hi"})
    await h.handle({"kind": "response", "session_id": "s1", "text": "hello back"})

    await asyncio.sleep(0.05)
    assert (sess.matrix_thread_root, "[Codex] 👤 hi") in shared_matrix.thread_posts
    assert (sess.matrix_thread_root, "[Codex] 🤖 hello back") in shared_matrix.thread_posts
    await sup.shutdown()


@pytest.mark.asyncio
async def test_direct_response_does_not_duplicate_transcript_backed_session(
    reg: Registry, sup: Supervisor, shared_matrix: FakeMatrixIO, tmp_path
) -> None:
    transcript = tmp_path / "tx.jsonl"
    transcript.write_text("")
    route = CodexRoute(zellij_session="main", zellij_pane_id="11", pid=200)
    h = EventHandlers(
        reg,
        sup,
        shared_matrix,
        codex_route_resolver=lambda _sid, _cwd, _tx: route,
    )
    await h.handle(_start(agent="codex") | {"transcript_path": str(transcript)})
    sess = reg.get_session("s1")
    assert sess is not None and sess.matrix_thread_root is not None

    await h.handle({"kind": "response", "session_id": "s1", "text": "hello back"})

    await asyncio.sleep(0.05)
    assert shared_matrix.thread_posts == []
    await sup.shutdown()


@pytest.mark.asyncio
async def test_auto_recover_only_when_predecessor_dead(reg: Registry, sup: Supervisor) -> None:
    """Auto-recovery uses session_is_alive — a still-running predecessor is NOT hijacked."""
    matrix = FakeMatrixIO()
    h = EventHandlers(reg, sup, matrix)
    # Set up a "predecessor" — current process counts as 'alive' because session_is_alive
    # with no info returns True. We can't easily simulate a dead predecessor in this test
    # without mocking, so just ensure that an existing-named row in the same cwd is NOT
    # auto-stolen by a new session.
    await h.handle(_start(sid="old", cwd="/proj"))
    await h.handle({"kind": "name", "session_id": "old", "name": "proj-name"})
    matrix.top_level_posts.clear()
    await h.handle(_start(sid="new", cwd="/proj"))
    new_sess = reg.get_session("new")
    assert new_sess is not None
    assert new_sess.name is None  # not hijacked (predecessor still 'alive')
    await sup.shutdown()


@pytest.mark.asyncio
async def test_event_after_ended_self_heals_status_and_reattaches_reader(
    reg: Registry, sup: Supervisor, tmp_path
) -> None:
    """A prompt/notification arriving for a session previously marked ended
    must flip status back to active and re-attach the transcript reader,
    so a stale session_end can't permanently mute the conversation."""
    matrix = FakeMatrixIO()
    h = EventHandlers(reg, sup, matrix)
    transcript = tmp_path / "tx.jsonl"
    transcript.write_text("")
    await h.handle(_start(sid="s1") | {"transcript_path": str(transcript)})
    await h.handle({"kind": "end", "session_id": "s1", "reason": "exit"})
    session = reg.get_session("s1")
    assert session is not None
    assert session.status == "ended"
    assert "s1" not in sup._readers
    # A fresh hook event arrives — CC must be back.
    await h.handle(
        {
            "kind": "notification",
            "session_id": "s1",
            "message": "Claude needs your permission to use Bash",
        }
    )
    session = reg.get_session("s1")
    assert session is not None
    assert session.status == "active"
    assert "s1" in sup._readers
    await sup.shutdown()


@pytest.mark.asyncio
async def test_hook_text_not_mirrored_while_transcript_reader_attached(
    reg: Registry, sup: Supervisor, shared_matrix: FakeMatrixIO, tmp_path
) -> None:
    """A stale NULL transcript_path must not re-enable the hook-text fallback.

    prompt.sh/stop.sh payloads can reach a session row that was auto-created
    without a transcript_path. The attached reader is the real signal that
    something else already mirrors this text; mirroring it here too posts the
    same prompt twice.
    """
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("")
    h = EventHandlers(reg, sup, shared_matrix)
    await h.handle(_start() | {"transcript_path": str(transcript)})
    await h.handle({"kind": "name", "session_id": "s1", "name": "myproj"})
    assert sup.has_reader("s1")
    # Simulate the row having been created by a hook that carried no path.
    reg._c().execute("UPDATE sessions SET transcript_path=NULL WHERE cc_session_id='s1'")

    await h.handle({"kind": "prompt", "session_id": "s1", "text": "hello"})
    await h.handle({"kind": "response", "session_id": "s1", "text": "hi"})
    await asyncio.sleep(0.05)

    assert shared_matrix.thread_posts == []
    await sup.shutdown()


@pytest.mark.asyncio
async def test_prompt_hook_backfills_transcript_path_and_attaches_reader(
    reg: Registry, sup: Supervisor, shared_matrix: FakeMatrixIO, tmp_path
) -> None:
    """A row auto-created from a payload that carried no transcript_path must
    pick one up from a later hook, otherwise the reader never attaches and the
    hook-text fallback keeps mirroring a session we could tail properly."""
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("")
    h = EventHandlers(reg, sup, shared_matrix)
    # Row exists but predates any payload that carried a transcript path.
    await h.handle(_start())
    session = reg.get_session("s1")
    assert session is not None
    assert session.transcript_path is None
    assert not sup.has_reader("s1")

    await h.handle(
        {
            "kind": "prompt",
            "session_id": "s1",
            "text": "hello",
            "cwd": "/x",
            "transcript_path": str(transcript),
        }
    )
    await asyncio.sleep(0.05)

    session = reg.get_session("s1")
    assert session is not None
    assert session.transcript_path == str(transcript)
    assert sup.has_reader("s1")
    assert shared_matrix.thread_posts == []
    await sup.shutdown()


_QUESTIONS = [{"question": "Pick?", "header": "Pick", "options": [{"label": "A"}, {"label": "B"}]}]


@pytest.mark.asyncio
async def test_question_hook_posts_form_in_thread(
    reg: Registry, sup: Supervisor, shared_matrix: FakeMatrixIO
) -> None:
    h = EventHandlers(reg, sup, shared_matrix)
    await h.handle(_start())
    reg.set_name("s1", "proj")
    reg.set_matrix_thread_root("s1", "$TOP:server")
    await h.handle({"kind": "question", "session_id": "s1", "questions": _QUESTIONS})
    await asyncio.sleep(0.05)

    assert any("❓" in text and "1. A" in text for _, text in shared_matrix.thread_posts)
    assert reg.get_pending_question("s1") is not None
    await h.handle({"kind": "question_done", "session_id": "s1"})
    await asyncio.sleep(0.05)
    assert reg.get_pending_question("s1") is None
    await sup.shutdown()


@pytest.mark.asyncio
async def test_finished_turn_clears_a_stale_form(reg: Registry, sup: Supervisor) -> None:
    h = EventHandlers(reg, sup, FakeMatrixIO())
    await h.handle(_start())
    reg.set_pending_question("s1", _QUESTIONS)
    await h.handle({"kind": "response", "session_id": "s1", "text": "done"})

    assert reg.get_pending_question("s1") is None
    await sup.shutdown()


@pytest.mark.asyncio
async def test_thinking_mid_turn_keeps_the_open_form(reg: Registry, sup: Supervisor) -> None:
    h = EventHandlers(reg, sup, FakeMatrixIO())
    await h.handle(_start())
    reg.set_pending_question("s1", _QUESTIONS)
    await h.handle({"kind": "thinking", "session_id": "s1", "text": "pondering"})

    assert reg.get_pending_question("s1") is not None
    await sup.shutdown()


@pytest.mark.asyncio
async def test_restarted_session_drops_the_old_form(reg: Registry, sup: Supervisor) -> None:
    h = EventHandlers(reg, sup, FakeMatrixIO())
    await h.handle(_start())
    reg.set_pending_question("s1", _QUESTIONS)
    await h.handle({**_start(), "resumed": True})

    assert reg.get_pending_question("s1") is None
    await sup.shutdown()


@pytest.mark.asyncio
async def test_ended_session_drops_its_form(reg: Registry, sup: Supervisor) -> None:
    h = EventHandlers(reg, sup, FakeMatrixIO())
    await h.handle(_start())
    reg.set_pending_question("s1", _QUESTIONS)
    await h.handle({"kind": "end", "session_id": "s1"})

    assert reg.get_pending_question("s1") is None
    await sup.shutdown()


DEAD_PID = 2**22 + 12345


@pytest.mark.asyncio
async def test_end_dead_sessions_ends_codex_sessions_whose_process_is_gone(
    reg: Registry, sup: Supervisor, shared_matrix: FakeMatrixIO, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr("slackbot.process_liveness._PROC", tmp_path)
    reg.upsert_session("dead", "/x", "main", "1", agent="codex", cc_pid=DEAD_PID)
    reg.set_name("dead", "old-work")
    reg.set_matrix_thread_root("dead", "$root")
    reg.upsert_session("live", "/x", "main", "2", agent="codex", cc_pid=os.getpid())
    handlers = EventHandlers(reg, sup, shared_matrix)

    assert await handlers.end_dead_sessions() == 1

    dead = reg.get_session("dead")
    live = reg.get_session("live")
    assert dead is not None and dead.status == "ended"
    assert live is not None and live.status == "active"
    assert shared_matrix.edits == [("$root", top_level_text("old-work", "/x", "ended", "codex"))]


@pytest.mark.asyncio
async def test_end_dead_sessions_leaves_claude_to_its_end_hook(
    reg: Registry, sup: Supervisor, shared_matrix: FakeMatrixIO, tmp_path, monkeypatch
) -> None:
    """Claude's recorded pid is a short-lived hook parent, so a dead pid
    proves nothing; its SessionEnd hook reports the end instead."""
    monkeypatch.setattr("slackbot.process_liveness._PROC", tmp_path)
    reg.upsert_session("c1", "/x", "main", "1", agent="claude", cc_pid=DEAD_PID)
    handlers = EventHandlers(reg, sup, shared_matrix)

    assert await handlers.end_dead_sessions() == 0
    c1 = reg.get_session("c1")
    assert c1 is not None and c1.status == "active"


@pytest.mark.asyncio
async def test_antigravity_start_opens_thread_and_mirrors_the_first_prompt(
    reg: Registry, sup: Supervisor, shared_matrix: FakeMatrixIO, tmp_path
) -> None:
    """Antigravity fires SessionStart after it wrote the first prompt step, so
    the reader must start at the top of a new session's transcript."""
    transcript = tmp_path / "transcript_full.jsonl"
    first_step = {
        "step_index": 0,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "content": "<USER_REQUEST>\nfix the test\n</USER_REQUEST>",
    }
    transcript.write_text(json.dumps(first_step) + "\n")
    h = EventHandlers(reg, sup, shared_matrix)

    await h.handle(
        _start(sid="conv-1", cwd="/home/robin/proj", agent="antigravity")
        | {"transcript_path": str(transcript)}
    )
    await sup.pump_readers()
    await asyncio.sleep(0.05)

    sess = reg.get_session("conv-1")
    assert sess is not None
    assert sess.agent == "antigravity"
    assert sess.name == "antigravity-proj-conv1"
    assert shared_matrix.top_level_posts[0].startswith(
        top_level_text("antigravity-proj-conv1", "/home/robin/proj", "active", "antigravity")[:30]
    )
    assert any("fix the test" in text for _root, text in shared_matrix.thread_posts)
    await sup.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["antigravity", "pi"])
async def test_end_dead_sessions_covers_other_agents_tracked_by_pid(
    reg: Registry, sup: Supervisor, shared_matrix: FakeMatrixIO, tmp_path, monkeypatch, agent: str
) -> None:
    monkeypatch.setattr("slackbot.process_liveness._PROC", tmp_path)
    reg.upsert_session("conv-1", "/x", "main", "1", agent=agent, cc_pid=DEAD_PID)
    handlers = EventHandlers(reg, sup, shared_matrix)

    assert await handlers.end_dead_sessions() == 1


@pytest.mark.asyncio
async def test_pi_session_mirrors_hook_text_renames_and_ends(
    reg: Registry, sup: Supervisor, shared_matrix: FakeMatrixIO
) -> None:
    """pi has no transcript to tail: its extension sends prompt and response
    text in the events, renames through "name", and reports its own end."""
    h = EventHandlers(reg, sup, shared_matrix)

    await h.handle(_start(sid="pi-1", cwd="/home/robin/proj", agent="pi"))
    sess = reg.get_session("pi-1")
    assert sess is not None and sess.matrix_thread_root is not None
    assert sess.agent == "pi"
    assert shared_matrix.top_level_posts[0].startswith("🟢 Pi: pi-proj-")

    await h.handle({"kind": "prompt", "session_id": "pi-1", "text": "hi"})
    await h.handle({"kind": "thinking", "session_id": "pi-1", "text": "they greet me"})
    await h.handle({"kind": "response", "session_id": "pi-1", "text": "hello back"})
    await asyncio.sleep(0.05)
    root = sess.matrix_thread_root
    assert [text for r, text in shared_matrix.thread_posts if r == root] == [
        "[Pi] 👤 hi",
        "[Pi] 💭\n\n> they greet me",
        "[Pi] 🤖 hello back",
    ]

    await h.handle({"kind": "name", "session_id": "pi-1", "name": "audit"})
    renamed = reg.get_session("pi-1")
    assert renamed is not None and renamed.name == "audit"
    assert shared_matrix.edits[-1][1].startswith("🟢 Pi: audit")

    await h.handle({"kind": "end", "session_id": "pi-1"})
    ended = reg.get_session("pi-1")
    assert ended is not None and ended.status == "ended"
    assert "(ended)" in shared_matrix.edits[-1][1]
    await sup.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent", "inherits_thread"),
    [("claude", True), ("codex", False), ("gemini", False), ("antigravity", False), ("pi", False)],
)
async def test_new_session_in_a_dead_sessions_pane(
    reg: Registry, sup: Supervisor, agent: str, inherits_thread: bool
) -> None:
    """Claude gets a new session id on /clear, so a new session in the pane of a
    dead one takes over its thread. The other agents keep their session id when
    resumed, so a new id is a new conversation and gets its own thread;
    inheriting folded unrelated sessions into one old thread."""
    matrix = FakeMatrixIO()
    route = CodexRoute(zellij_session="main", zellij_pane_id="31", pid=DEAD_PID)
    h = EventHandlers(reg, sup, matrix, codex_route_resolver=lambda _sid, _cwd, _tx: route)
    await h.handle(_start(sid="old", cwd="/home/robin", pane="31", agent=agent))
    await h.handle({"kind": "name", "session_id": "old", "name": "Startup"})
    old = reg.get_session("old")
    assert old is not None and old.matrix_thread_root is not None
    reg.refresh_liveness("old", "main", "31", DEAD_PID)
    matrix.top_level_posts.clear()

    await h.handle(_start(sid="new", cwd="/home/robin", pane="31", agent=agent))

    new = reg.get_session("new")
    assert new is not None
    if inherits_thread:
        assert new.name == "Startup"
        assert new.matrix_thread_root == old.matrix_thread_root
        assert matrix.top_level_posts == []
    else:
        assert new.name is not None and new.name != "Startup"
        assert new.matrix_thread_root not in (None, old.matrix_thread_root)
        assert len(matrix.top_level_posts) == 1
        kept = reg.get_session("old")
        assert kept is not None and kept.name == "Startup"
    await sup.shutdown()
