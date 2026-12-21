"""Drives the host's zellij multiplexer via subprocess calls (no shell)."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

# Codex's composer treats an Enter that arrives within this long of fast typed
# input as part of a paste and inserts a newline instead of submitting
# (PASTE_ENTER_SUPPRESS_WINDOW in codex-rs/tui/src/bottom_pane/paste_burst.rs).
CODEX_PASTE_ENTER_WINDOW_SECONDS = 0.12
# Pause between typing text and pressing Enter, with margin over that window.
ENTER_AFTER_TEXT_DELAY_SECONDS = 0.4


class ZellijError(RuntimeError):
    pass


class ZellijActuator:
    def __init__(self) -> None:
        # Serialize multi-call actions so their key sequences stay ordered.
        self._lock = asyncio.Lock()

    async def deliver(self, session: str, pane_id: str, text: str) -> None:
        async with self._lock:
            await self._zellij(session, "action", "write-chars", "--pane-id", pane_id, text)
            await asyncio.sleep(ENTER_AFTER_TEXT_DELAY_SECONDS)
            await self._zellij(session, "action", "write", "--pane-id", pane_id, "13")

    async def deliver_keys(self, session: str, pane_id: str, keys: list[str]) -> None:
        """Send a sequence of named keys to one pane.

        Used for navigating TUI option lists (e.g. CC's AskUserQuestion)
        where typing the literal option number would land in the "Other"
        free-text field instead of selecting the option.
        """
        if not keys:
            return
        async with self._lock:
            await self._zellij(
                session,
                "action",
                "send-keys",
                "--pane-id",
                pane_id,
                *keys,
            )

    async def spawn_pane_with_command(
        self,
        session: str,
        command_argv: tuple[str, ...] | list[str],
        initial_text: str,
        delay_seconds: float,
        *,
        cwd: str | None = None,
    ) -> None:
        """Open a new pane in *cwd* (default: the home folder) running
        *command_argv*, then type *initial_text* + Enter.

        zellij reports new-pane as successful even when the command cannot
        start (e.g. not on the zellij server's PATH), so after delay_seconds
        the pane is checked and a ZellijError raised if its command exited.

        Holds the lock through the whole sequence so other deliveries can't
        steal focus between the new-pane and the write-chars. The sleep
        blocks other zellij actuations for delay_seconds — acceptable at
        single-user scale; tune via SLACKBOT_NEW_PANE_DELAY_SECONDS.

        Fails with a helpful message if the target session doesn't exist;
        the user is expected to keep the agent-only session (e.g. "ai")
        permanently alive via the systemd unit at systemd/zellij-ai.service
        or by running it manually once.
        """
        if not command_argv:
            raise ZellijError("spawn_pane_with_command requires a non-empty command")
        if not await self._session_exists(session):
            raise ZellijError(
                f"zellij session '{session}' is not running. "
                f"Start it once with `zellij --session {session}` (Ctrl+q to "
                f"detach), or enable the systemd unit at "
                f"systemd/zellij-ai.service to keep it always up."
            )
        async with self._lock:
            # Without --cwd zellij inherits the focused pane's folder, which is
            # arbitrary from the bot's point of view.
            pane_id = await self._zellij(
                session, "action", "new-pane", "--cwd", cwd or str(Path.home()), "--", *command_argv
            )
            await asyncio.sleep(delay_seconds)
            await self._raise_if_pane_exited(session, pane_id.strip(), command_argv)
            if initial_text:
                await self._zellij(session, "action", "write-chars", initial_text)
                await asyncio.sleep(ENTER_AFTER_TEXT_DELAY_SECONDS)
                await self._zellij(session, "action", "write", "13")

    async def _raise_if_pane_exited(
        self, session: str, pane_id: str, command_argv: tuple[str, ...] | list[str]
    ) -> None:
        listing = await self._zellij(session, "action", "list-panes", "--json", "--state")
        number = pane_id.removeprefix("terminal_")
        pane = next(
            (
                p
                for p in json.loads(listing)
                if not p.get("is_plugin") and str(p.get("id")) == number
            ),
            None,
        )
        command = " ".join(command_argv)
        if pane is None:
            raise ZellijError(f"pane {pane_id} for `{command}` closed right after starting")
        if pane.get("exited"):
            raise ZellijError(
                f"`{command}` exited with status {pane.get('exit_status')} right after "
                f"starting in pane {pane_id}; check that it is on the PATH of zellij "
                f"session '{session}' or configure an absolute path"
            )

    async def _session_exists(self, session: str) -> bool:
        """True iff *session* appears in `zellij list-sessions --short -n`."""
        result = await asyncio.to_thread(
            subprocess.run,
            ["zellij", "list-sessions", "--short", "--no-formatting"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            # No sessions at all is the documented exit-code-1 case.
            return False
        names = {line.strip() for line in result.stdout.splitlines() if line.strip()}
        return session in names

    async def _zellij(self, session: str, *args: str, allow_already: bool = False) -> str:
        cmd = ["zellij", "--session", session, *args]
        result = await asyncio.to_thread(
            subprocess.run, cmd, capture_output=True, text=True, check=False
        )
        if result.returncode != 0:
            stderr = result.stderr
            if isinstance(stderr, bytes):
                stderr = stderr.decode(errors="replace")
            stderr = stderr.strip()
            # zellij exits non-zero with "already focused" - that's the desired
            # state for us, not a failure.
            if allow_already and "already focused" in stderr:
                log.debug("zellij focus no-op (pane already focused): %s", " ".join(args))
                return ""
            raise ZellijError(f"zellij {' '.join(args)} -> {result.returncode}: {stderr}")
        log.debug("zellij ok: %s", " ".join(args))
        stdout = result.stdout
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        return stdout
