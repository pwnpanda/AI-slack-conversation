"""Matrix-side slash-style commands typed as top-level room messages.

`/new <name>` — spawn a fresh CC pane in zellij, type `/rn <name>` into it.
`/newCodex <name>` — spawn a fresh Codex pane in zellij, type `rn <name>` into it.
`/newAgy <name>` — spawn a fresh Antigravity CLI pane in zellij, type `rn <name>` into it.
`/newPi <name>` — spawn a fresh pi pane in zellij started as `pi --name <name>`.
`/resume <name>` — spawn a CC pane resuming the named session (`claude --resume <name>`).
`/help` or `/?` — list every command the bot understands (also works inside a thread).
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Protocol

from slackbot.registry import Registry

log = logging.getLogger(__name__)

_NEW_PATTERN = re.compile(r"^/new\s+(\S+)\s*$")
_NEW_CODEX_PATTERN = re.compile(r"^/newCodex\s+(\S+)\s*$")
_NEW_AGY_PATTERN = re.compile(r"^/newAgy\s+(\S+)\s*$")
_NEW_PI_PATTERN = re.compile(r"^/newPi\s+(\S+)\s*$")
_RESUME_PATTERN = re.compile(r"^/resume\s+(\S+)\s*$")
_LOCAL_PATTERN = re.compile(r"^/local(?:\s+(.+))?$", re.DOTALL)
_HELP_COMMANDS = ("/help", "/?")

HELP_TEXT = """**Commands**

_Top-level message in the room:_
- `/new <name>` — open a new Claude pane in the `ai` zellij session, named `<name>`
- `/newCodex <name>` — open a new Codex pane in the `ai` zellij session, named `<name>`
- `/newAgy <name>` — open a new Antigravity CLI pane in the `ai` zellij session, named `<name>`
- `/newPi <name>` — open a new pi pane in the `ai` zellij session, named `<name>`
- `/resume <name>` — open a pane resuming the named Claude session
- `/local <prompt>` — start a streamed conversation with the local model (your account only)
- `/help` or `/?` — show this list

_Reply inside a session's thread:_
- any text — typed into that session's pane
- in a `/local` thread, any text continues the local-model conversation; a tool
  approval prompt takes `y` (run) or `n` (refuse)
- while Claude shows a ❓ question form — answers the next question: an option
  number, `1,3` for pick-any, or your own words; several at once one per line or
  as numbers on one line (`2 1 1,3`); `cancel` dismisses the form
- `/del` or `/delete` — delete the whole thread
- `/help` or `/?` — show this list

_Reaction on a session's top-level message:_
- 🗑️ — delete the whole thread"""


def is_help_command(text: str) -> bool:
    """True if *text* asks for the command list, wherever it was sent."""
    return text.strip().lower() in _HELP_COMMANDS


class _MatrixIOProto(Protocol):
    async def post_in_thread(
        self, thread_root: str, text: str, room_id: str | None = None
    ) -> str: ...
    async def react(self, ts: str, emoji: str, room_id: str | None = None) -> None: ...


class _ActuatorProto(Protocol):
    async def spawn_pane_with_command(
        self,
        session: str,
        command_argv: tuple[str, ...] | list[str],
        initial_text: str,
        delay_seconds: float,
        *,
        cwd: str | None = None,
    ) -> None: ...


class _LocalChatProto(Protocol):
    def is_approver(self, sender: str) -> bool: ...
    def start_background(self, room_id: str, thread_root: str, prompt: str) -> None: ...


class MatrixCommandHandler:
    """Dispatch top-level Matrix messages that start with a slash command."""

    def __init__(
        self,
        reg: Registry,
        matrix: _MatrixIOProto,
        actuator: _ActuatorProto,
        *,
        zellij_session: str,
        new_pane_command: tuple[str, ...],
        new_codex_pane_command: tuple[str, ...],
        new_agy_pane_command: tuple[str, ...],
        new_pi_pane_command: tuple[str, ...],
        new_pane_delay_seconds: float,
        local_chat: _LocalChatProto | None = None,
    ) -> None:
        self._reg = reg
        self._matrix = matrix
        self._actuator = actuator
        self._zellij_session = zellij_session
        self._new_pane_command = new_pane_command
        self._new_codex_pane_command = new_codex_pane_command
        self._new_agy_pane_command = new_agy_pane_command
        self._new_pi_pane_command = new_pi_pane_command
        self._new_pane_delay_seconds = new_pane_delay_seconds
        self._local_chat = local_chat

    async def maybe_handle(self, room_id: str, text: str, msg_ts: str, sender: str) -> bool:
        """Return True if *text* matched a command and was handled.

        `/local` from anyone but the local chat's approver is logged and ignored (still
        True): auto-allowed local-model tools include shell access.
        """
        stripped = text.strip()
        if is_help_command(stripped):
            await self._matrix.post_in_thread(msg_ts, HELP_TEXT, room_id=room_id)
            return True
        m = _LOCAL_PATTERN.match(stripped)
        if m:
            await self._handle_local(room_id, msg_ts, m.group(1), sender)
            return True
        m = _NEW_CODEX_PATTERN.match(stripped)
        if m:
            name = m.group(1)
            await self._handle_new(
                room_id=room_id,
                name=name,
                msg_ts=msg_ts,
                command_argv=self._new_codex_pane_command,
                initial_text=f"rn {name}",
                command_name="new Codex",
            )
            return True
        m = _NEW_PI_PATTERN.match(stripped)
        if m:
            name = m.group(1)
            # pi names the session from its own flag, so nothing is typed into
            # the pane and no keystrokes can mix with whatever has focus.
            await self._handle_new(
                room_id=room_id,
                name=name,
                msg_ts=msg_ts,
                command_argv=(*self._new_pi_pane_command, "--name", name),
                initial_text="",
                command_name="new pi",
            )
            return True
        m = _NEW_AGY_PATTERN.match(stripped)
        if m:
            name = m.group(1)
            await self._handle_new(
                room_id=room_id,
                name=name,
                msg_ts=msg_ts,
                command_argv=self._new_agy_pane_command,
                initial_text=f"rn {name}",
                command_name="new Antigravity",
            )
            return True
        m = _NEW_PATTERN.match(stripped)
        if m:
            name = m.group(1)
            await self._handle_new(
                room_id=room_id,
                name=name,
                msg_ts=msg_ts,
                command_argv=self._new_pane_command,
                initial_text=f"/rn {name}",
                command_name="new",
            )
            return True
        m = _RESUME_PATTERN.match(stripped)
        if m:
            await self._handle_resume(room_id=room_id, name=m.group(1), msg_ts=msg_ts)
            return True
        return False

    async def _handle_local(
        self, room_id: str, msg_ts: str, prompt: str | None, sender: str
    ) -> None:
        if self._local_chat is None:
            await self._matrix.post_in_thread(
                msg_ts,
                "❌ Local model integration is not configured on this host.",
                room_id=room_id,
            )
            return
        if not self._local_chat.is_approver(sender):
            log.warning("ignoring /local from %s in %s", sender, room_id)
            return
        if not prompt or not prompt.strip():
            await self._matrix.post_in_thread(
                msg_ts,
                "Usage: `/local <prompt>`",
                room_id=room_id,
            )
            return
        self._local_chat.start_background(room_id, msg_ts, prompt.strip())

    async def _handle_new(
        self,
        room_id: str,
        name: str,
        msg_ts: str,
        *,
        command_argv: tuple[str, ...],
        initial_text: str,
        command_name: str,
    ) -> None:
        existing = self._reg.get_session_by_name(name, room_id=room_id)
        if existing is not None:
            await self._matrix.react(msg_ts, "x", room_id=room_id)
            await self._matrix.post_in_thread(
                msg_ts,
                f"❌ Name `{name}` already in use by session "
                f"`{existing.cc_session_id}` (status: {existing.status}). "
                f"Pick a different name or rename the existing one.",
                room_id=room_id,
            )
            return
        await self._matrix.react(msg_ts, "hourglass_flowing_sand", room_id=room_id)
        try:
            await self._actuator.spawn_pane_with_command(
                session=self._zellij_session,
                command_argv=command_argv,
                initial_text=initial_text,
                delay_seconds=self._new_pane_delay_seconds,
            )
        except Exception as exc:
            log.exception("spawn_pane_with_command failed for %s %s", command_name, name)
            await self._matrix.post_in_thread(
                msg_ts,
                f"❌ Failed to spawn {command_name} pane: {exc}",
                room_id=room_id,
            )
            return
        await self._matrix.react(msg_ts, "white_check_mark", room_id=room_id)

    async def _handle_resume(self, room_id: str, name: str, msg_ts: str) -> None:
        """Spawn a CC pane resuming the named session.

        `claude --resume <name>` only searches the sessions of the folder it
        runs in, and new panes open in the home folder. So a Claude session
        the registry knows is resumed by id from its own folder; CC's
        SessionStart hook then re-binds the existing Matrix thread by sid.
        An unknown name falls back to `--resume <name>` from the home folder.
        """
        await self._matrix.react(msg_ts, "hourglass_flowing_sand", room_id=room_id)
        resume_target, cwd = self._resume_target(name, room_id)
        try:
            await self._actuator.spawn_pane_with_command(
                session=self._zellij_session,
                command_argv=(*self._new_pane_command, "--resume", resume_target),
                initial_text="",
                delay_seconds=self._new_pane_delay_seconds,
                cwd=cwd,
            )
        except Exception as exc:
            log.exception("spawn_pane_with_command failed for /resume %s", name)
            await self._matrix.post_in_thread(
                msg_ts,
                f"❌ Failed to spawn resume pane for `{name}`: {exc}",
                room_id=room_id,
            )
            return
        await self._matrix.react(msg_ts, "white_check_mark", room_id=room_id)

    def _resume_target(self, name: str, room_id: str) -> tuple[str, str | None]:
        """Return (what to pass to --resume, folder to open the pane in)."""
        sess = self._reg.get_session_by_name(name, room_id) or self._reg.get_session_by_name(name)
        if sess is None or sess.agent != "claude" or not Path(sess.cwd).is_dir():
            return name, None
        return sess.cc_session_id, sess.cwd
