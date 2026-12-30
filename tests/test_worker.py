import asyncio
from dataclasses import dataclass, field

import pytest

from slackbot.question_form import parse_questions
from slackbot.worker import Worker


@dataclass
class FakeMatrixIO:
    posts: list[tuple[str, str]] = field(default_factory=list)
    reacts: list[tuple[str, str]] = field(default_factory=list)
    top_level_posts: list[str] = field(default_factory=list)
    edits: list[tuple[str, str]] = field(default_factory=list)
    _seq: int = 0

    def room_for_agent(self, agent: str) -> str:
        return f"!{agent}:server"

    def has_user_client(self) -> bool:
        return False

    async def post_in_thread(self, thread_root, text, room_id=None, as_user=False):
        self.posts.append((thread_root, text))
        self._seq += 1
        return f"$thr.{self._seq}"

    async def post_top_level(self, text, room_id=None, as_user=False):
        self.top_level_posts.append(text)
        self._seq += 1
        return f"$top.{self._seq}"

    async def edit_top_level(self, ts, text, room_id=None):
        self.edits.append((ts, text))

    async def react(self, ts, emoji, room_id=None):
        self.reacts.append((ts, emoji))


@dataclass
class FakeActuator:
    deliveries: list[tuple[str, str, str]] = field(default_factory=list)
    key_deliveries: list[tuple[str, str, list[str]]] = field(default_factory=list)

    async def deliver(self, session, pane_id, text):
        self.deliveries.append((session, pane_id, text))

    async def deliver_keys(self, session, pane_id, keys):
        self.key_deliveries.append((session, pane_id, list(keys)))


def _bound_session(reg, sid, agent="claude"):
    """Helper: create a registered+named session with a thread."""
    reg.upsert_session(sid, "/x", "main", "13", agent=agent, matrix_room_id="!claude:server")
    reg.set_name(sid, "myproj")
    reg.set_matrix_thread_root(sid, "$TOP1:server")


@pytest.mark.asyncio
async def test_worker_mirrors_assistant_response(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    await worker.enqueue({"kind": "response", "uuid": "a1", "parentUuid": "u1", "text": "hello"})
    await worker.stop()

    assert matrix.posts == [("$TOP1:server", "[Claude] 🤖 hello")]
    reg.close()


@pytest.mark.asyncio
async def test_worker_dedupes_by_uuid(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    ev = {"kind": "response", "uuid": "a1", "parentUuid": "u1", "text": "hello"}
    await worker.enqueue(ev)
    await worker.enqueue(ev)
    await worker.stop()

    assert len(matrix.posts) == 1
    reg.close()


@pytest.mark.asyncio
async def test_worker_delivers_matrix_reply_to_pane(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix = FakeMatrixIO()
    actuator = FakeActuator()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=actuator)
    await worker.start()

    await worker.enqueue({"kind": "matrix_reply", "text": "do X", "msg_ts": "$MSG1:server"})
    await worker.stop()

    assert actuator.deliveries == [("main", "13", "do X")]
    assert ("$MSG1:server", "white_check_mark") in matrix.reacts
    reg.close()


@pytest.mark.asyncio
async def test_worker_suppresses_echoed_prompt_after_delivery(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    # Matrix reply is delivered to pane → echo expected.
    await worker.enqueue({"kind": "matrix_reply", "text": "ping", "msg_ts": "$MSG1:server"})
    # Transcript reader will see the user typing it and emit prompt with same text.
    await worker.enqueue({"kind": "prompt", "uuid": "u1", "parentUuid": None, "text": "ping"})
    await worker.stop()

    # The matrix reply's reaction was added, but the prompt was suppressed (not mirrored).
    assert ("$MSG1:server", "white_check_mark") in matrix.reacts
    assert matrix.posts == []  # no 👤 ping mirrored
    reg.close()


@pytest.mark.asyncio
async def test_worker_suppresses_echo_despite_trailing_whitespace(tmp_db_path: str) -> None:
    """Element X appends a trailing space to message bodies; CC strips it when
    recording the prompt. Echo suppression must survive that whitespace delta,
    otherwise every Matrix reply gets mirrored back into its own thread."""
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    # Delivered body carries Element X's trailing space.
    await worker.enqueue({"kind": "matrix_reply", "text": "ping ", "msg_ts": "$MSG1:server"})
    # Transcript reader sees CC's stripped prompt.
    await worker.enqueue({"kind": "prompt", "uuid": "u1", "parentUuid": None, "text": "ping"})
    await worker.stop()

    assert matrix.posts == []  # no 👤 echo mirrored back
    reg.close()


@pytest.mark.asyncio
async def test_worker_mirrors_organic_prompt(tmp_db_path: str) -> None:
    """A prompt that didn't come from a Matrix delivery IS mirrored."""
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    await worker.enqueue({"kind": "prompt", "uuid": "u1", "parentUuid": None, "text": "what's up"})
    await worker.stop()

    assert matrix.posts == [("$TOP1:server", "[Claude] 👤 what's up")]
    reg.close()


@pytest.mark.asyncio
async def test_worker_skips_unbound_session(tmp_db_path: str) -> None:
    """If the session has no thread (not /rn'd or auto-recovered), buffer or skip."""
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    reg.upsert_session("s1", "/x", "main", "13", agent="claude")
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    await worker.enqueue({"kind": "response", "uuid": "a1", "parentUuid": "u1", "text": "hi"})
    await worker.stop()

    # No thread yet → no Matrix post. Event log holds it for replay.
    assert matrix.posts == []
    reg.close()


@pytest.mark.asyncio
async def test_notification_is_marked_resolved_on_next_prompt(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    await worker.enqueue(
        {
            "kind": "notification",
            "message": "Claude waiting",
            "tool_request": 'Bash({"command":"ls"})',
        }
    )
    await worker.enqueue({"kind": "prompt", "uuid": "u1", "parentUuid": None, "text": "go ahead"})
    await worker.stop()

    # We posted the notification, then the prompt, then EDITED the notification.
    assert len(matrix.posts) == 2  # notification + prompt
    assert len([e for e in matrix.edits if "resolved" in e[1]]) == 1
    edited_ts, edited_text = next(e for e in matrix.edits if "resolved" in e[1])
    assert "resolved" in edited_text
    assert "Claude waiting" in edited_text
    reg.close()


@pytest.mark.asyncio
async def test_notification_is_marked_resolved_on_response(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    await worker.enqueue({"kind": "notification", "message": "needs input"})
    await worker.enqueue({"kind": "response", "uuid": "a1", "parentUuid": "u1", "text": "done"})
    await worker.stop()

    assert len([e for e in matrix.edits if "resolved" in e[1]]) == 1
    assert any("resolved" in e[1] for e in matrix.edits)
    reg.close()


@pytest.mark.asyncio
async def test_notification_is_marked_resolved_on_matrix_reply(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    await worker.enqueue({"kind": "notification", "message": "approve?"})
    await worker.enqueue({"kind": "matrix_reply", "text": "1", "msg_ts": "$MSG1:server"})
    await worker.stop()

    assert len([e for e in matrix.edits if "resolved" in e[1]]) == 1
    assert any("resolved" in e[1] for e in matrix.edits)
    reg.close()


@pytest.mark.asyncio
async def test_back_to_back_notifications_resolve_previous(tmp_db_path: str) -> None:
    """When a second notification arrives, the first must be marked resolved
    and the second becomes the new pending row."""
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    await worker.enqueue({"kind": "notification", "message": "first?"})
    await worker.enqueue({"kind": "notification", "message": "second?"})
    await worker.stop()

    # Two notifications posted, the first one edited as resolved.
    assert len(matrix.posts) == 2
    first_ts = "$thr.1"
    second_ts = "$thr.2"
    assert len([e for e in matrix.edits if "resolved" in e[1]]) == 1
    edited_ts, edited_text = next(e for e in matrix.edits if "resolved" in e[1])
    assert edited_ts == first_ts
    assert "resolved" in edited_text
    assert "first?" in edited_text

    # The second notification is now the pending one.
    pending = reg.consume_pending_notification("s1")
    assert pending is not None
    assert pending["ts"] == second_ts
    assert "second?" in pending["text"]
    reg.close()


@pytest.mark.asyncio
async def test_no_pending_notification_is_a_noop(tmp_db_path: str) -> None:
    """A prompt without a preceding notification should not call edit."""
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    await worker.enqueue({"kind": "prompt", "uuid": "u1", "parentUuid": None, "text": "hi"})
    await worker.stop()

    assert [e for e in matrix.edits if "resolved" in e[1]] == []
    reg.close()


@pytest.mark.asyncio
async def test_numeric_reply_without_pending_question_types_normally(
    tmp_db_path: str,
) -> None:
    """When no question is pending, '1' should NOT navigate — it should
    just be typed (so it works for permission prompts as before)."""
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix = FakeMatrixIO()
    actuator = FakeActuator()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=actuator)
    await worker.start()
    await worker.enqueue({"kind": "matrix_reply", "text": "1", "msg_ts": "$M3"})
    await worker.stop()

    assert actuator.key_deliveries == []
    assert actuator.deliveries == [("main", "13", "1")]
    reg.close()


@pytest.mark.asyncio
async def test_mirror_marks_thread_fresh_with_yellow_marker(tmp_db_path: str, monkeypatch) -> None:
    """A mirrored response edits the top-level to 🟡 once, and schedules a
    revert. Subsequent mirrors within the window reset the timer without
    re-editing (no edit storm during a burst)."""
    import slackbot.worker as worker_mod
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    # Disable the scheduled revert sleep — we only care about the mark side.
    monkeypatch.setattr(worker_mod, "_RECENT_MARKER_SECONDS", 0.01)
    await worker.start()
    await worker.enqueue({"kind": "response", "uuid": "r1", "parentUuid": "u1", "text": "first"})
    await worker.enqueue({"kind": "response", "uuid": "r2", "parentUuid": "u1", "text": "second"})
    await worker.enqueue({"kind": "response", "uuid": "r3", "parentUuid": "u1", "text": "third"})
    await worker._queue.join()
    # Three responses mirrored — but only one mark edit (🆕), because each
    # subsequent mirror saw _fresh=True and only reset the timer.
    fresh_edits = [e for e in matrix.edits if "🆕" in e[1]]
    assert len(fresh_edits) == 1
    # Both edits keep the leading 🟢 — the marker is a trailing suffix
    # so the colour doesn't flicker in Element's room list.
    assert all(e[1].startswith("🟢 ") for e in matrix.edits)
    # Wait long enough for the revert task to fire (using the shortened delay).
    await asyncio.sleep(0.1)
    revert_edits = [e for e in matrix.edits if "🆕" not in e[1]]
    assert len(revert_edits) >= 1
    await worker.stop()
    reg.close()


@dataclass
class FakeMatrixIOWithUserClient(FakeMatrixIO):
    posts_with_flag: list[tuple[str, str, bool]] = field(default_factory=list)

    def has_user_client(self) -> bool:
        return True

    async def post_in_thread(self, thread_root, text, room_id=None, as_user=False):
        self.posts.append((thread_root, text))
        self.posts_with_flag.append((thread_root, text, as_user))
        self._seq += 1
        return f"$thr.{self._seq}"


@pytest.mark.asyncio
async def test_prompts_post_as_user_without_prefix_when_user_client_present(
    tmp_db_path: str,
) -> None:
    """With a user_client wired, the bot routes 👤 mirrors via the user
    account and drops the '[Claude] 👤 ' prefix — Element shows the
    user's avatar/name inline so the label is redundant."""
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix = FakeMatrixIOWithUserClient()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()
    await worker.enqueue({"kind": "prompt", "uuid": "u1", "parentUuid": None, "text": "hi there"})
    await worker.stop()
    # No prefix; posted via the user path.
    assert matrix.posts_with_flag == [("$TOP1:server", "hi there", True)]


@pytest.mark.asyncio
async def test_responses_still_post_as_bot_even_with_user_client(tmp_db_path: str) -> None:
    """Bot output (🤖 responses, notifications, errors) always posts under
    the bot account — only 👤 mirrors get routed through the user puppet."""
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix = FakeMatrixIOWithUserClient()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()
    await worker.enqueue({"kind": "response", "uuid": "r1", "parentUuid": "u1", "text": "answer"})
    await worker.stop()
    # Bot path: as_user is False.
    matching = [p for p in matrix.posts_with_flag if p[1].startswith("[Claude] 🤖")]
    assert len(matching) == 1
    assert matching[0][2] is False


@pytest.mark.asyncio
async def test_worker_recreates_top_level_for_named_session_without_thread(
    tmp_db_path: str,
) -> None:
    """A named session that lost its thread root (room switch) must get a new
    top-level. Nothing else recreates one once a session is named, so without
    this the session buffers its output forever and the room stays empty."""
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    reg.upsert_session("s1", "/x", "main", "13", agent="claude", matrix_room_id="!host:server")
    reg.set_name("s1", "myproj")  # named, but never thread-bound
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    await worker.enqueue({"kind": "response", "uuid": "a1", "parentUuid": "u1", "text": "hello"})
    await worker.stop()

    assert matrix.top_level_posts == ["🟢 Claude: myproj  ·  /x"]
    sess = reg.get_session("s1")
    assert sess is not None
    assert sess.matrix_thread_root == "$top.1"  # persisted, so later events reuse it
    assert matrix.posts == [("$top.1", "[Claude] 🤖 hello")]
    reg.close()


@pytest.mark.asyncio
async def test_worker_replays_buffered_events_into_recreated_thread(tmp_db_path: str) -> None:
    """Output buffered while the session had no thread is posted into the new
    thread, oldest first, ahead of the event that triggered the recreation."""
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    reg.upsert_session("s1", "/x", "main", "13", agent="claude", matrix_room_id="!host:server")
    reg.set_name("s1", "myproj")
    reg.buffer_event("s1", "response", '{"text":"older","agent":"claude"}')
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    await worker.enqueue({"kind": "response", "uuid": "a1", "parentUuid": "u1", "text": "newer"})
    await worker.stop()

    assert [text for _, text in matrix.posts] == [
        "[Claude] 🤖 older",
        "[Claude] 🤖 newer",
    ]
    assert reg.drain_unposted("s1") == []  # buffer consumed, not replayed twice
    reg.close()


@pytest.mark.asyncio
async def test_worker_still_buffers_when_session_is_unnamed(tmp_db_path: str) -> None:
    """An unnamed session has no label to post, so it must keep buffering
    rather than opening an anonymous top-level."""
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    reg.upsert_session("s1", "/x", "main", "13", agent="claude", matrix_room_id="!host:server")
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    await worker.enqueue({"kind": "response", "uuid": "a1", "parentUuid": "u1", "text": "hello"})
    await worker.stop()

    assert matrix.top_level_posts == []
    assert matrix.posts == []
    assert len(reg.drain_unposted("s1")) == 1
    reg.close()


_FORM = [
    {
        "question": "Which color?",
        "header": "Color",
        "multiSelect": False,
        "options": [{"label": "Red"}, {"label": "Green"}],
    },
    {
        "question": "Which pets?",
        "header": "Pets",
        "multiSelect": True,
        "options": [{"label": "Cat"}, {"label": "Dog"}, {"label": "Fish"}],
    },
]


async def _run_worker(reg, events, actuator=None):
    matrix = FakeMatrixIO()
    actuator = actuator or FakeActuator()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=actuator)
    await worker.start()
    for event in events:
        await worker.enqueue(event)
    await worker.stop()
    return matrix, actuator


@pytest.mark.asyncio
async def test_question_event_posts_form_and_remembers_it(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix, _ = await _run_worker(reg, [{"kind": "question", "questions": _FORM}])

    [(_, text)] = matrix.posts
    assert text.startswith("[Claude] ❓ ")
    assert "Which color?" in text and "3. Fish" in text
    assert parse_questions((reg.get_pending_question("s1") or {})["questions"]) == parse_questions(
        _FORM
    )
    reg.close()


@pytest.mark.asyncio
async def test_question_event_without_questions_is_ignored(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix, _ = await _run_worker(reg, [{"kind": "question", "questions": []}])

    assert matrix.posts == []
    assert reg.get_pending_question("s1") is None
    reg.close()


@pytest.mark.asyncio
async def test_reply_answers_open_form_with_keys(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    reg.set_pending_question("s1", _FORM)
    matrix, actuator = await _run_worker(
        reg, [{"kind": "matrix_reply", "text": "2 1,3", "msg_ts": "$M1"}]
    )

    assert actuator.deliveries == []
    assert actuator.key_deliveries == [
        ("main", "13", ["Down", "Enter"]),
        ("main", "13", ["Space", "Down", "Down", "Space"]),
        ("main", "13", ["Right"]),
        ("main", "13", ["Enter"]),
    ]
    assert reg.get_pending_question("s1") is None
    assert ("$M1", "white_check_mark") in matrix.reacts
    reg.close()


@pytest.mark.asyncio
async def test_free_text_answer_is_typed_into_the_form(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    reg.set_pending_question("s1", _FORM[:1])
    _, actuator = await _run_worker(
        reg, [{"kind": "matrix_reply", "text": "purple please", "msg_ts": "$M1"}]
    )

    assert actuator.key_deliveries == [("main", "13", ["Down", "Down"])]
    assert actuator.deliveries == [("main", "13", "purple please")]
    reg.close()


@pytest.mark.asyncio
async def test_sentence_answers_current_question_and_names_the_next(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    reg.set_pending_question("s1", _FORM)
    matrix, actuator = await _run_worker(
        reg, [{"kind": "matrix_reply", "text": "Green, but darker", "msg_ts": "$M1"}]
    )

    assert actuator.key_deliveries == [("main", "13", ["Down", "Down"])]
    assert actuator.deliveries == [("main", "13", "Green, but darker")]
    assert (reg.get_pending_question("s1") or {})["answered"] == 1
    assert any("Next: **2. Pets**" in text for _, text in matrix.posts)
    assert ("$M1", "white_check_mark") in matrix.reacts
    reg.close()


@pytest.mark.asyncio
async def test_reply_to_last_question_submits_and_closes_the_form(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    reg.set_pending_question("s1", _FORM, answered=1)
    _, actuator = await _run_worker(
        reg, [{"kind": "matrix_reply", "text": "only the cat please", "msg_ts": "$M1"}]
    )

    assert actuator.deliveries == [("main", "13", "only the cat please")]
    assert actuator.key_deliveries[-2:] == [("main", "13", ["Enter"]), ("main", "13", ["Enter"])]
    assert reg.get_pending_question("s1") is None
    reg.close()


@pytest.mark.asyncio
async def test_cancel_reply_dismisses_the_form(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    reg.set_pending_question("s1", _FORM)
    _, actuator = await _run_worker(
        reg, [{"kind": "matrix_reply", "text": " Cancel ", "msg_ts": "$M1"}]
    )

    assert actuator.key_deliveries == [("main", "13", ["Esc"])]
    assert reg.get_pending_question("s1") is None
    reg.close()


@pytest.mark.asyncio
async def test_question_done_clears_form_and_marks_post_resolved(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix, _ = await _run_worker(
        reg,
        [{"kind": "question", "questions": _FORM}, {"kind": "question_done"}],
    )

    assert reg.get_pending_question("s1") is None
    assert any("resolved" in text for _, text in matrix.edits)
    reg.close()


@pytest.mark.asyncio
async def test_permission_notice_for_question_form_is_not_posted(tmp_db_path: str) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _bound_session(reg, "s1")
    matrix, _ = await _run_worker(
        reg,
        [
            {"kind": "question", "questions": _FORM},
            {
                "kind": "notification",
                "message": "Claude needs your permission",
                "tool_request": 'AskUserQuestion({"questions":[]})',
            },
        ],
    )

    assert len(matrix.posts) == 1
    assert parse_questions((reg.get_pending_question("s1") or {})["questions"]) == parse_questions(
        _FORM
    )
    reg.close()


def _bind_at(reg, monkeypatch, sid: str, root: str, when: float, room: str = "!claude:server"):
    """Register a named session whose thread root was posted at *when*."""
    monkeypatch.setattr("slackbot.registry.time.time", lambda: when)
    reg.upsert_session(sid, "/x", "main", "13", matrix_room_id=room)
    reg.set_name(sid, sid)
    reg.set_matrix_thread_root(sid, root)
    monkeypatch.undo()


def _buried_session(reg, monkeypatch, newer: int, newer_room: str = "!claude:server") -> None:
    _bind_at(reg, monkeypatch, "s1", "$OLD:server", 1000)
    for i in range(newer):
        _bind_at(reg, monkeypatch, f"other{i}", f"$NEW{i}:server", 2000 + i, room=newer_room)


@pytest.mark.asyncio
async def test_prompt_in_buried_thread_continues_at_the_bottom(
    tmp_db_path: str, monkeypatch
) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _buried_session(reg, monkeypatch, newer=5)
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    await worker.enqueue({"kind": "prompt", "text": "next step"})
    await worker.stop()

    sess = reg.get_session("s1")
    assert sess is not None
    new_root = sess.matrix_thread_root
    assert new_root not in (None, "$OLD:server")
    assert matrix.top_level_posts == ["🟢 Claude: s1  ·  /x"]
    link = "https://matrix.to/#/!claude:server/"
    assert (new_root, f"⤴ continued from {link}$OLD:server") in matrix.posts
    assert ("$OLD:server", f"⤵ continues further down: {link}{new_root}") in matrix.posts
    assert ("$OLD:server", f"⤵ Claude: s1  ·  /x  (moved down: {link}{new_root})") in matrix.edits
    assert (new_root, "[Claude] 👤 next step") in matrix.posts
    assert not reg.thread_is_buried("s1", 5)
    reg.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("newer", "newer_room"),
    [(4, "!claude:server"), (5, "!elsewhere:server")],
)
async def test_thread_in_view_stays_put(
    tmp_db_path: str, monkeypatch, newer: int, newer_room: str
) -> None:
    """Fewer than five newer threads, or newer threads in another room, leave it."""
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _buried_session(reg, monkeypatch, newer=newer, newer_room=newer_room)
    matrix = FakeMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    await worker.enqueue({"kind": "prompt", "text": "next step"})
    await worker.stop()

    assert matrix.top_level_posts == []
    assert matrix.posts == [("$OLD:server", "[Claude] 👤 next step")]
    reg.close()


@pytest.mark.asyncio
async def test_matrix_reply_in_buried_thread_moves_it_down(tmp_db_path: str, monkeypatch) -> None:
    """The reply lands in the old thread; the answer and the echo follow the move."""
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _buried_session(reg, monkeypatch, newer=5)
    matrix = FakeMatrixIO()
    actuator = FakeActuator()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=actuator)
    await worker.start()

    await worker.enqueue({"kind": "matrix_reply", "text": "go on", "msg_ts": "$reply"})
    await worker.enqueue({"kind": "prompt", "text": "go on"})
    await worker.enqueue({"kind": "response", "uuid": "a1", "text": "done"})
    await worker.stop()

    sess = reg.get_session("s1")
    assert sess is not None
    assert actuator.deliveries == [("main", "13", "go on")]
    assert ("$reply", "white_check_mark") in matrix.reacts
    assert len(matrix.top_level_posts) == 1
    assert (sess.matrix_thread_root, "[Claude] 🤖 done") in matrix.posts
    assert not any(text.endswith("go on") for _, text in matrix.posts)
    reg.close()


@dataclass
class FailingTopLevelMatrixIO(FakeMatrixIO):
    async def post_top_level(self, text, room_id=None, as_user=False):
        raise RuntimeError("homeserver down")


@pytest.mark.asyncio
async def test_prompt_still_mirrored_when_moving_fails(tmp_db_path: str, monkeypatch) -> None:
    from slackbot.registry import Registry

    reg = Registry(tmp_db_path)
    reg.open()
    _buried_session(reg, monkeypatch, newer=5)
    matrix = FailingTopLevelMatrixIO()
    worker = Worker(sid="s1", reg=reg, matrix=matrix, actuator=FakeActuator())
    await worker.start()

    await worker.enqueue({"kind": "prompt", "text": "next step"})
    await worker.stop()

    assert matrix.posts == [("$OLD:server", "[Claude] 👤 next step")]
    sess = reg.get_session("s1")
    assert sess is not None and sess.matrix_thread_root == "$OLD:server"
    reg.close()
