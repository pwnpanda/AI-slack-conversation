from dataclasses import dataclass, field

import pytest

from slackbot.matrix_commands import HELP_TEXT, MatrixCommandHandler
from slackbot.registry import Registry


@dataclass
class _FakeMatrix:
    in_thread: list[tuple[str, str, str]] = field(default_factory=list)
    reactions: list[tuple[str, str, str]] = field(default_factory=list)
    _seq: int = 100

    async def post_in_thread(self, thread_root: str, text: str, room_id: str | None = None) -> str:
        self._seq += 1
        self.in_thread.append((thread_root, text, room_id or ""))
        return f"$thr.{self._seq}"

    async def react(self, ts: str, emoji: str, room_id: str | None = None) -> None:
        self.reactions.append((ts, emoji, room_id or ""))


@dataclass
class _FakeActuator:
    spawns: list[dict] = field(default_factory=list)
    raise_on_spawn: Exception | None = None

    async def spawn_pane_with_command(
        self, session, command_argv, initial_text, delay_seconds, *, cwd=None
    ) -> None:
        self.spawns.append(
            {
                "session": session,
                "command_argv": tuple(command_argv),
                "initial_text": initial_text,
                "delay_seconds": delay_seconds,
                "cwd": cwd,
            }
        )
        if self.raise_on_spawn is not None:
            raise self.raise_on_spawn


ROBIN = "@robin:server"


@dataclass
class _FakeLocalChat:
    starts: list[tuple[str, str, str]] = field(default_factory=list)

    def is_approver(self, sender: str) -> bool:
        return sender == ROBIN

    def start_background(self, room_id: str, thread_root: str, prompt: str) -> None:
        self.starts.append((room_id, thread_root, prompt))


def _handler(reg, matrix, actuator=None, local_chat=None):
    return MatrixCommandHandler(
        reg=reg,
        matrix=matrix,
        actuator=actuator or _FakeActuator(),
        zellij_session="main",
        new_pane_command=("claude", "--dangerously-skip-permissions"),
        new_codex_pane_command=("codex",),
        new_agy_pane_command=("agy",),
        new_pi_pane_command=("pi",),
        new_pane_delay_seconds=0.01,
        local_chat=local_chat,
    )


@pytest.mark.asyncio
async def test_new_spawns_pane_and_types_rn_when_name_free(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    matrix = _FakeMatrix()
    actuator = _FakeActuator()
    cmd = _handler(reg, matrix, actuator)
    handled = await cmd.maybe_handle(
        room_id="!x:server", text="/new kbd", msg_ts="$MSG1:server", sender=ROBIN
    )
    assert handled is True
    assert len(actuator.spawns) == 1
    spawn = actuator.spawns[0]
    assert spawn["session"] == "main"
    assert spawn["command_argv"] == ("claude", "--dangerously-skip-permissions")
    assert spawn["initial_text"] == "/rn kbd"
    # Hourglass before, checkmark after.
    emojis = [r[1] for r in matrix.reactions if r[0] == "$MSG1:server"]
    assert "hourglass_flowing_sand" in emojis
    assert "white_check_mark" in emojis
    reg.close()


@pytest.mark.asyncio
async def test_new_codex_spawns_pane_and_types_rn_when_name_free(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    matrix = _FakeMatrix()
    actuator = _FakeActuator()
    cmd = _handler(reg, matrix, actuator)

    handled = await cmd.maybe_handle(
        room_id="!codex:server", text="/newCodex audit", msg_ts="$CODEX1:server", sender=ROBIN
    )

    assert handled is True
    assert actuator.spawns == [
        {
            "session": "main",
            "command_argv": ("codex",),
            "initial_text": "rn audit",
            "delay_seconds": 0.01,
            "cwd": None,
        }
    ]
    assert ("$CODEX1:server", "hourglass_flowing_sand", "!codex:server") in matrix.reactions
    assert ("$CODEX1:server", "white_check_mark", "!codex:server") in matrix.reactions
    reg.close()


@pytest.mark.asyncio
async def test_new_codex_refuses_when_name_already_in_use(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    reg.upsert_session("existing", "/x", "main", "1", matrix_room_id="!codex:server")
    reg.claim_name("existing", "audit")
    matrix = _FakeMatrix()
    actuator = _FakeActuator()
    cmd = _handler(reg, matrix, actuator)

    handled = await cmd.maybe_handle(
        "!codex:server", "/newCodex audit", "$CODEX2:server", sender=ROBIN
    )

    assert handled is True
    assert actuator.spawns == []
    assert any("already in use" in body for _, body, _ in matrix.in_thread)
    assert ("$CODEX2:server", "x", "!codex:server") in matrix.reactions
    reg.close()


@pytest.mark.asyncio
async def test_new_codex_spawn_failure_is_reported(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    matrix = _FakeMatrix()
    actuator = _FakeActuator(raise_on_spawn=RuntimeError("zellij ai not running"))
    cmd = _handler(reg, matrix, actuator)

    await cmd.maybe_handle("!codex:server", "/newCodex audit", "$CODEX3:server", sender=ROBIN)

    assert any("Failed to spawn new Codex pane" in body for _, body, _ in matrix.in_thread)
    assert not any(emoji == "white_check_mark" for _, emoji, _ in matrix.reactions)
    reg.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/newCodex", "/newCodexx audit", "/newcodex audit"])
async def test_new_codex_rejects_malformed_commands(tmp_db_path: str, text: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    actuator = _FakeActuator()
    cmd = _handler(reg, _FakeMatrix(), actuator)

    assert await cmd.maybe_handle("!codex:server", text, "$CODEX4:server", sender=ROBIN) is False
    assert actuator.spawns == []
    reg.close()


@pytest.mark.asyncio
async def test_new_refuses_when_name_already_in_use(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    reg.upsert_session("existing", "/x", "main", "1", matrix_room_id="!x:server")
    reg.claim_name("existing", "kbd")
    reg.set_matrix_thread_root("existing", "$TOLD:server")
    matrix = _FakeMatrix()
    actuator = _FakeActuator()
    cmd = _handler(reg, matrix, actuator)
    handled = await cmd.maybe_handle(
        room_id="!x:server", text="/new kbd", msg_ts="$MSG2:server", sender=ROBIN
    )
    assert handled is True
    assert actuator.spawns == []  # no pane spawned on collision
    assert any("already in use" in t[1] for t in matrix.in_thread)
    assert ("$MSG2:server", "x", "!x:server") in matrix.reactions
    reg.close()


@pytest.mark.asyncio
async def test_handler_ignores_non_command_text(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    cmd = _handler(reg, _FakeMatrix())
    assert (
        await cmd.maybe_handle(room_id="!x:server", text="hello there", msg_ts="m", sender=ROBIN)
        is False
    )
    assert (
        await cmd.maybe_handle(room_id="!x:server", text="/new", msg_ts="m", sender=ROBIN) is False
    )
    assert (
        await cmd.maybe_handle(room_id="!x:server", text="/newx foo", msg_ts="m", sender=ROBIN)
        is False
    )
    reg.close()


@pytest.mark.asyncio
async def test_spawn_failure_is_reported(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    matrix = _FakeMatrix()
    actuator = _FakeActuator(raise_on_spawn=RuntimeError("zellij not running"))
    cmd = _handler(reg, matrix, actuator)
    await cmd.maybe_handle(
        room_id="!x:server", text="/new kbd", msg_ts="$MSG3:server", sender=ROBIN
    )
    assert any("Failed to spawn new pane" in t[1] for t in matrix.in_thread)
    # Hourglass reaction set, but no success checkmark.
    emojis = [r[1] for r in matrix.reactions if r[0] == "$MSG3:server"]
    assert "hourglass_flowing_sand" in emojis
    assert "white_check_mark" not in emojis
    reg.close()


@pytest.mark.asyncio
async def test_name_uniqueness_is_per_room(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    reg.upsert_session("existing", "/x", "main", "1", matrix_room_id="!a:server")
    reg.claim_name("existing", "kbd")
    cmd = _handler(reg, _FakeMatrix(), _FakeActuator())
    # Same name in a different room should be allowed.
    assert (
        await cmd.maybe_handle(room_id="!b:server", text="/new kbd", msg_ts="m", sender=ROBIN)
        is True
    )
    reg.close()


@pytest.mark.asyncio
async def test_resume_spawns_pane_with_resume_flag(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    matrix = _FakeMatrix()
    actuator = _FakeActuator()
    cmd = _handler(reg, matrix, actuator)
    handled = await cmd.maybe_handle(
        room_id="!claude:s", text="/resume Finance", msg_ts="$M1", sender=ROBIN
    )
    assert handled is True
    assert len(actuator.spawns) == 1
    spawn = actuator.spawns[0]
    assert spawn["command_argv"][-2:] == ("--resume", "Finance")
    # initial_text empty: CC starts directly, no typing needed.
    assert spawn["initial_text"] == ""
    # Both hourglass and checkmark on the user's command message.
    emojis = [r[1] for r in matrix.reactions if r[0] == "$M1"]
    assert "hourglass_flowing_sand" in emojis
    assert "white_check_mark" in emojis
    reg.close()


@pytest.mark.asyncio
async def test_resume_known_session_opens_in_its_folder_by_id(tmp_db_path: str, tmp_path) -> None:
    """`claude --resume <name>` only searches the current folder's sessions,
    so a session from another folder must be resumed by id from its own cwd."""
    reg = Registry(tmp_db_path)
    reg.open()
    project = tmp_path / "proj"
    project.mkdir()
    reg.upsert_session("sid-local", str(project), None, None, matrix_room_id="!claude:s")
    reg.set_name("sid-local", "local-llm")
    actuator = _FakeActuator()
    cmd = _handler(reg, _FakeMatrix(), actuator)
    await cmd.maybe_handle(
        room_id="!claude:s", text="/resume local-llm", msg_ts="$M3", sender=ROBIN
    )
    spawn = actuator.spawns[0]
    assert spawn["command_argv"][-2:] == ("--resume", "sid-local")
    assert spawn["cwd"] == str(project)
    reg.close()


@pytest.mark.asyncio
async def test_resume_known_session_with_missing_folder_falls_back_to_name(
    tmp_db_path: str, tmp_path
) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    reg.upsert_session("sid-gone", str(tmp_path / "gone"), None, None, matrix_room_id="!claude:s")
    reg.set_name("sid-gone", "old")
    actuator = _FakeActuator()
    cmd = _handler(reg, _FakeMatrix(), actuator)
    await cmd.maybe_handle(room_id="!claude:s", text="/resume old", msg_ts="$M4", sender=ROBIN)
    spawn = actuator.spawns[0]
    assert spawn["command_argv"][-2:] == ("--resume", "old")
    assert spawn["cwd"] is None
    reg.close()


@pytest.mark.asyncio
async def test_resume_ignores_non_claude_session_with_that_name(tmp_db_path: str, tmp_path) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    reg.upsert_session(
        "sid-codex", str(tmp_path), None, None, agent="codex", matrix_room_id="!claude:s"
    )
    reg.set_name("sid-codex", "shared")
    actuator = _FakeActuator()
    cmd = _handler(reg, _FakeMatrix(), actuator)
    await cmd.maybe_handle(room_id="!claude:s", text="/resume shared", msg_ts="$M5", sender=ROBIN)
    assert actuator.spawns[0]["command_argv"][-2:] == ("--resume", "shared")
    reg.close()


@pytest.mark.asyncio
async def test_resume_spawn_failure_is_reported(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    matrix = _FakeMatrix()
    actuator = _FakeActuator(raise_on_spawn=RuntimeError("zellij ai not running"))
    cmd = _handler(reg, matrix, actuator)
    await cmd.maybe_handle(room_id="!claude:s", text="/resume Finance", msg_ts="$M2", sender=ROBIN)
    assert any("Failed to spawn resume pane" in t[1] for t in matrix.in_thread)
    emojis = [r[1] for r in matrix.reactions if r[0] == "$M2"]
    assert "white_check_mark" not in emojis
    reg.close()


@pytest.mark.asyncio
async def test_resume_pattern_rejects_extra_args(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    cmd = _handler(reg, _FakeMatrix(), _FakeActuator())
    assert await cmd.maybe_handle(room_id="!c:s", text="/resume", msg_ts="m", sender=ROBIN) is False
    assert (
        await cmd.maybe_handle(room_id="!c:s", text="/resumex Finance", msg_ts="m", sender=ROBIN)
        is False
    )
    reg.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/help", "/?", "  /HELP  "])
async def test_help_replies_with_command_list(tmp_db_path: str, text: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    matrix = _FakeMatrix()
    actuator = _FakeActuator()
    cmd = _handler(reg, matrix, actuator)
    handled = await cmd.maybe_handle(
        room_id="!x:server", text=text, msg_ts="$H:server", sender=ROBIN
    )
    assert handled is True
    assert len(matrix.in_thread) == 1
    root, body, room = matrix.in_thread[0]
    assert (root, room) == ("$H:server", "!x:server")
    for command in (
        "/new",
        "/newCodex",
        "/newAgy",
        "/resume",
        "/local",
        "/del",
        "/help",
        "/?",
        "🗑️",
    ):
        assert command in body
    assert actuator.spawns == []
    reg.close()


@pytest.mark.asyncio
async def test_help_rejects_trailing_text(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    matrix = _FakeMatrix()
    cmd = _handler(reg, matrix)
    assert (
        await cmd.maybe_handle(room_id="!x:server", text="/help me", msg_ts="m", sender=ROBIN)
        is False
    )
    assert (
        await cmd.maybe_handle(room_id="!x:server", text="/??", msg_ts="m", sender=ROBIN) is False
    )
    assert matrix.in_thread == []
    reg.close()


@pytest.mark.asyncio
async def test_local_command_starts_model_conversation(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    local_chat = _FakeLocalChat()
    cmd = _handler(reg, _FakeMatrix(), local_chat=local_chat)

    handled = await cmd.maybe_handle("!room", "/local Replace cats with DOG", "$root", sender=ROBIN)

    assert handled is True
    assert local_chat.starts == [("!room", "$root", "Replace cats with DOG")]
    reg.close()


@pytest.mark.asyncio
async def test_local_command_reports_missing_configuration(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    matrix = _FakeMatrix()
    cmd = _handler(reg, matrix)

    assert await cmd.maybe_handle("!room", "/local hello", "$root", sender=ROBIN) is True
    assert "not configured" in matrix.in_thread[-1][1]
    reg.close()


@pytest.mark.asyncio
async def test_local_command_from_other_account_is_ignored(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    matrix = _FakeMatrix()
    local_chat = _FakeLocalChat()
    cmd = _handler(reg, matrix, local_chat=local_chat)

    handled = await cmd.maybe_handle("!room", "/local run rm -rf", "$root", sender="@eve:server")

    assert handled is True
    assert local_chat.starts == []
    assert matrix.in_thread == []
    reg.close()


@pytest.mark.asyncio
async def test_other_commands_still_accept_any_sender(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    matrix = _FakeMatrix()
    cmd = _handler(reg, matrix, local_chat=_FakeLocalChat())

    assert await cmd.maybe_handle("!room", "/help", "$h", sender="@eve:server") is True
    assert matrix.in_thread[-1][1] == HELP_TEXT
    reg.close()


@pytest.mark.asyncio
async def test_new_agy_spawns_pane_and_types_rn_when_name_free(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    matrix = _FakeMatrix()
    actuator = _FakeActuator()
    cmd = _handler(reg, matrix, actuator)

    handled = await cmd.maybe_handle(
        room_id="!r:server", text="/newAgy audit", msg_ts="$AGY1:server", sender=ROBIN
    )

    assert handled is True
    assert actuator.spawns == [
        {
            "session": "main",
            "command_argv": ("agy",),
            "initial_text": "rn audit",
            "delay_seconds": 0.01,
            "cwd": None,
        }
    ]
    assert ("$AGY1:server", "white_check_mark", "!r:server") in matrix.reactions
    reg.close()


@pytest.mark.asyncio
async def test_new_pi_starts_pi_with_its_name_flag_and_types_nothing(tmp_db_path: str) -> None:
    """pi takes the name as a flag, so nothing is typed into whatever pane has focus."""
    reg = Registry(tmp_db_path)
    reg.open()
    matrix = _FakeMatrix()
    actuator = _FakeActuator()
    cmd = _handler(reg, matrix, actuator)

    handled = await cmd.maybe_handle(
        room_id="!r:server", text="/newPi audit", msg_ts="$PI1:server", sender=ROBIN
    )

    assert handled is True
    assert actuator.spawns == [
        {
            "session": "main",
            "command_argv": ("pi", "--name", "audit"),
            "initial_text": "",
            "delay_seconds": 0.01,
            "cwd": None,
        }
    ]
    assert ("$PI1:server", "white_check_mark", "!r:server") in matrix.reactions
    reg.close()


@pytest.mark.asyncio
async def test_new_pi_refuses_a_name_already_in_use(tmp_db_path: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    reg.upsert_session("s1", "/x", "ai", "1", agent="pi", matrix_room_id="!r:server")
    reg.set_name("s1", "audit")
    matrix = _FakeMatrix()
    actuator = _FakeActuator()
    cmd = _handler(reg, matrix, actuator)

    await cmd.maybe_handle(room_id="!r:server", text="/newPi audit", msg_ts="$PI2", sender=ROBIN)

    assert actuator.spawns == []
    assert ("$PI2", "x", "!r:server") in matrix.reactions
    reg.close()
