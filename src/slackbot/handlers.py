"""HTTP event handlers: turn POSTed hook events into supervisor calls."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import UTC, datetime
from pathlib import PurePath
from typing import Any

from slackbot.codex_route import CodexRouteResolver, resolve_codex_route
from slackbot.events import top_level_text
from slackbot.process_liveness import ProcessSnapshot, session_is_alive
from slackbot.registry import Registry
from slackbot.supervisor import Supervisor

log = logging.getLogger(__name__)

# Agents whose recorded pid is the agent process itself (or the sandbox around
# it), so a vanished pid means the session ended. Codex and Antigravity have no
# session-end hook, and pi cannot report its end when its pane is closed. Claude is not listed: its
# pid is a short-lived hook parent, and its SessionEnd hook reports the end.
AGENTS_ENDED_BY_PID = ("codex", "antigravity", "pi")

# Agents whose new session inherits the thread of a recently ended session in
# the same pane. Claude starts a new session id on `/clear` (and on some
# `--resume` paths) while the conversation goes on. The other agents keep their
# session id when resumed, which already re-binds the thread, so for them a new
# id is a new conversation: inheriting folded unrelated sessions into one old
# thread, and a rename then edited that old top-level instead of showing a new one.
AGENTS_WITH_PANE_RECOVERY = ("claude",)


class EventHandlers:
    def __init__(
        self,
        reg: Registry,
        supervisor: Supervisor,
        matrix,
        *,
        codex_route_resolver: CodexRouteResolver = resolve_codex_route,
    ) -> None:
        self._reg = reg
        self._sup = supervisor
        self._matrix = matrix
        self._codex_route_resolver = codex_route_resolver
        self._start_lock = asyncio.Lock()
        self._prestart_announced: set[str] = set()
        # Strong refs to in-flight background edit tasks so asyncio doesn't
        # garbage-collect them mid-await (RUF006).
        self._inflight_edits: set[asyncio.Task] = set()

    async def handle(self, event: dict[str, Any]) -> None:
        kind = event.get("kind", "")
        sid = event.get("session_id", "")
        if not sid:
            log.warning("event missing session_id: %r", event)
            return
        if kind != "prestart":
            event = self._route_codex_event(event)
        method = getattr(self, f"_on_{kind}", None)
        if method is None:
            log.warning("no handler for kind=%s", kind)
            return
        if kind in {"start", "prestart"}:
            async with self._start_lock:
                await method(event)
        else:
            await method(event)
        await self._sup.touch(sid)

    async def _on_prestart(self, ev: dict[str, Any]) -> None:
        sid = str(ev["session_id"])
        if (
            _agent(ev.get("agent")) != "codex"
            or not ev.get("cwd")
            or not ev.get("zellij_session")
            or not ev.get("zellij_pane_id")
        ):
            log.warning("invalid Codex prestart event for %s", sid)
            return
        if sid in self._prestart_announced:
            return
        prior = self._reg.get_session(sid)
        created_root = prior is None or prior.matrix_thread_root is None
        if created_root:
            await self._on_start(ev)
        sess = self._reg.get_session(sid)
        if sess is None or sess.matrix_thread_root is None:
            return
        if created_root:
            self._reg.set_status(sid, "pending")
        await self._matrix.post_in_thread(
            sess.matrix_thread_root,
            "Codex session ready. Reply here to start.",
            room_id=sess.matrix_room_id,
        )
        self._prestart_announced.add(sid)

    def _route_codex_event(self, event: dict[str, Any]) -> dict[str, Any]:
        sid = str(event["session_id"])
        sess = self._reg.get_session(sid)
        agent = _agent(event.get("agent") or (sess.agent if sess else None))
        if agent != "codex":
            return event
        cwd = str(event.get("cwd") or (sess.cwd if sess else ""))
        transcript_path = event.get("transcript_path") or (sess.transcript_path if sess else None)
        route = self._codex_route_resolver(sid, cwd, transcript_path)
        routed = dict(event)
        if route is None:
            if sess is not None and sess.status == "pending" and sess.zellij_pane_id:
                routed["zellij_session"] = sess.zellij_session
                routed["zellij_pane_id"] = sess.zellij_pane_id
                routed["cc_pid"] = sess.cc_pid
                return routed
            routed["zellij_session"] = None
            routed["zellij_pane_id"] = None
            routed["cc_pid"] = None
            routed["_codex_route_unresolved"] = True
            log.warning("no unique Codex TUI route for session %s", sid)
            return routed
        routed["zellij_session"] = route.zellij_session
        routed["zellij_pane_id"] = route.zellij_pane_id
        routed["cc_pid"] = route.pid
        return routed

    async def _on_start(self, ev: dict[str, Any]) -> None:
        sid = ev["session_id"]
        prior = self._reg.get_session(sid)
        agent = _agent(ev.get("agent"))
        room_id = self._matrix.room_for_agent(agent)
        cwd = ev["cwd"]
        zellij_session = ev.get("zellij_session")
        cc_pid = _int_or_none(ev.get("cc_pid"))
        transcript_path = ev.get("transcript_path") or None

        self._reg.upsert_session(
            sid,
            cwd,
            zellij_session,
            ev.get("zellij_pane_id"),
            agent=agent,
            matrix_room_id=room_id,
            cc_pid=cc_pid,
            transcript_path=transcript_path,
        )

        # A (re)started process never inherits an open question form: a form
        # left over from the previous process would turn replies into keys.
        self._reg.clear_pending_question(sid)
        if transcript_path:
            # Antigravity fires SessionStart after writing the first prompt
            # step. Its transcript belongs to this conversation alone, so a
            # new session reads it from the top instead of from EOF.
            start_offset = 0 if prior is None and agent == "antigravity" else None
            self._sup.attach_reader(sid, transcript_path, start_offset=start_offset)
        await self._sup.get_or_create(sid)

        if prior and prior.name and prior.matrix_thread_root:
            await self._matrix.edit_top_level(
                prior.matrix_thread_root,
                top_level_text(prior.name, prior.cwd, "active", prior.agent),
                room_id=prior.matrix_room_id,
            )
            return

        recovered = None
        if ev.get("kind") != "prestart" and agent in AGENTS_WITH_PANE_RECOVERY:
            recovered = self._reg.find_recoverable_session(
                zellij_session=zellij_session,
                zellij_pane_id=ev.get("zellij_pane_id"),
                cwd=cwd,
                agent=agent,
                exclude_sid=sid,
            )
        if (
            recovered
            and recovered.name
            and not session_is_alive(recovered.cc_session_id, recovered.cc_pid, recovered.name)
        ):
            await self._on_name(
                {
                    "kind": "name",
                    "session_id": sid,
                    "name": recovered.name,
                    "auto_recovered": True,
                }
            )
            return

        if _auto_registers(agent) and not ev.get("_codex_route_unresolved"):
            await self._on_name(
                {
                    "kind": "name",
                    "session_id": sid,
                    "name": _auto_name(agent, cwd, sid),
                }
            )

    async def _on_name(self, ev: dict[str, Any]) -> None:
        sid = ev["session_id"]
        new_name = ev["name"]
        sess = self._reg.get_session(sid)
        if sess is None:
            log.warning("name event for unknown session %s", sid)
            return
        if sess.name == new_name:
            return

        if sess.name is None:
            # First time naming this session: claim across the registry.
            prior_thread = self._reg.claim_name(sid, new_name)
            sess = self._reg.get_session(sid)
            assert sess is not None
            if prior_thread:
                marker = "auto-rebound" if ev.get("auto_recovered") else "resumed"
                await self._matrix.post_in_thread(
                    prior_thread,
                    f"─── 🔄 {marker} in new session @ {_iso_now()} ───",
                    room_id=sess.matrix_room_id,
                )
            else:
                event_id = await self._matrix.post_top_level(
                    top_level_text(new_name, sess.cwd, "active", sess.agent),
                    room_id=sess.matrix_room_id,
                )
                self._reg.set_matrix_thread_root(sid, event_id)

            # Replay buffered events into the worker.
            worker = await self._sup.get_or_create(sid)
            for buffered in self._reg.drain_unposted(sid):
                data = json.loads(buffered.payload)
                replay = {"kind": buffered.kind, **data}
                await worker.enqueue(replay)
                self._reg.mark_event_posted(buffered.id, "replayed")
        else:
            # Rename: update the existing thread header in-place.
            self._reg.set_name(sid, new_name)
            if sess.matrix_thread_root:
                await self._matrix.edit_top_level(
                    sess.matrix_thread_root,
                    top_level_text(new_name, sess.cwd, sess.status, sess.agent),
                    room_id=sess.matrix_room_id,
                )

    async def _on_end(self, ev: dict[str, Any]) -> None:
        sid = ev["session_id"]
        self._reg.set_status(sid, "ended")
        self._reg.clear_pending_question(sid)
        sess = self._reg.get_session(sid)
        if sess and sess.name and sess.matrix_thread_root:
            await self._matrix.edit_top_level(
                sess.matrix_thread_root,
                top_level_text(sess.name, sess.cwd, "ended", sess.agent),
                room_id=sess.matrix_room_id,
            )
        self._sup.detach_reader(sid)

    async def end_dead_sessions(self) -> int:
        """End active sessions of agents tracked by pid whose process is
        gone, so the daemon stops watching their transcripts. Returns how many
        ended. A later event from such a session marks it active again."""
        snapshot = ProcessSnapshot()
        now = time.time()
        ended = 0
        for sess in self._reg.list_active_for_agents(AGENTS_ENDED_BY_PID):
            if snapshot.has_ended(sess.cc_session_id, sess.cc_pid, now - sess.last_event_at):
                await self._on_end({"session_id": sess.cc_session_id})
                ended += 1
        if ended:
            log.info("ended %d session(s) whose agent process is gone", ended)
        return ended

    async def _on_notification(self, ev: dict[str, Any]) -> None:
        sid = ev["session_id"]
        # Refresh runtime fields opportunistically (cc_pid keeps drift in check).
        self._refresh_runtime(sid, ev)
        worker = await self._sup.get_or_create(sid)
        await worker.enqueue(
            {
                "kind": "notification",
                "message": ev.get("message", ""),
                "tool_request": ev.get("tool_request", ""),
                "context": ev.get("context", ""),
            }
        )

    async def _on_question(self, ev: dict[str, Any]) -> None:
        """Claude opened an AskUserQuestion form (PreToolUse hook)."""
        sid = ev["session_id"]
        self._refresh_runtime(sid, ev)
        worker = await self._sup.get_or_create(sid)
        await worker.enqueue({"kind": "question", "questions": ev.get("questions")})

    async def _on_question_done(self, ev: dict[str, Any]) -> None:
        """The AskUserQuestion form was answered (PostToolUse hook)."""
        sid = ev["session_id"]
        self._refresh_runtime(sid, ev)
        worker = await self._sup.get_or_create(sid)
        await worker.enqueue({"kind": "question_done"})

    async def _on_prompt(self, ev: dict[str, Any]) -> None:
        await self._mirror_hook_text(ev, "prompt")

    async def _on_response(self, ev: dict[str, Any]) -> None:
        await self._mirror_hook_text(ev, "response")

    async def _on_thinking(self, ev: dict[str, Any]) -> None:
        await self._mirror_hook_text(ev, "thinking")

    async def _mirror_hook_text(self, ev: dict[str, Any], kind: str) -> None:
        """Mirror text carried by the hook itself, for agents with no transcript.

        Claude and Codex both write a transcript that the reader mirrors, so
        this is the fallback for a session we cannot tail. Both conditions
        matter: `transcript_path` can be stale-NULL on a row auto-created by a
        hook payload, and an attached reader means the same text is already on
        its way to Matrix — mirroring here too posts it twice.
        """
        sid = ev["session_id"]
        self._refresh_runtime(sid, ev)
        # A submitted prompt or a finished turn means no question form is open
        # any more, e.g. it was dismissed in the pane without PostToolUse firing.
        # A stale form would make later replies drive keys instead of typing.
        # Thinking happens mid-turn, so it says nothing about the form.
        if kind != "thinking":
            self._reg.clear_pending_question(sid)
        sess = self._reg.get_session(sid)
        text = str(ev.get("text", ""))
        if sess is None or not text:
            return
        if sess.transcript_path or self._sup.has_reader(sid):
            return
        worker = await self._sup.get_or_create(sid)
        await worker.enqueue({"kind": kind, "text": text})

    async def _on_error(self, ev: dict[str, Any]) -> None:
        sid = ev["session_id"]
        self._refresh_runtime(sid, ev)
        worker = await self._sup.get_or_create(sid)
        await worker.enqueue({"kind": "error", "text": ev.get("text", "")})

    def _refresh_runtime(self, sid: str, ev: dict[str, Any]) -> None:
        sess = self._reg.get_session(sid)
        if sess is None:
            # First hook arrival for a CC that pre-dates the current registry
            # (typical after the Slack→Matrix migration that dropped the DB,
            # or any other registry reset). Stub a row so subsequent events
            # can mirror; cwd is unknown until the next session_start fires.
            agent = _agent(ev.get("agent"))
            room_id = self._matrix.room_for_agent(agent)
            self._reg.upsert_session(
                sid,
                ev.get("cwd") or "(unknown)",
                ev.get("zellij_session"),
                ev.get("zellij_pane_id"),
                agent=agent,
                matrix_room_id=room_id,
                cc_pid=_int_or_none(ev.get("cc_pid")),
                transcript_path=ev.get("transcript_path"),
            )
            sess = self._reg.get_session(sid)
            log.info("auto-created session row for unknown sid %s (agent=%s)", sid, agent)
            if sess is None:
                return
        # Back-fill the transcript path from any hook that carries one. A row
        # created from a payload that omitted it would otherwise never get a
        # reader, leaving the hook-text fallback mirroring a session we can
        # tail properly — and posting each prompt twice once one does attach.
        new_transcript = ev.get("transcript_path")
        if new_transcript and not sess.transcript_path:
            self._reg.set_transcript_path(sid, new_transcript)
            sess = self._reg.get_session(sid) or sess
        unresolved_codex_route = bool(ev.get("_codex_route_unresolved"))
        if unresolved_codex_route:
            self._reg.clear_runtime_route(sid)
            sess = self._reg.get_session(sid) or sess
        cc_pid = None if unresolved_codex_route else _int_or_none(ev.get("cc_pid"))
        zellij_session = (
            None if unresolved_codex_route else (ev.get("zellij_session") or sess.zellij_session)
        )
        zellij_pane_id = (
            None if unresolved_codex_route else (ev.get("zellij_pane_id") or sess.zellij_pane_id)
        )
        self._reg.refresh_liveness(
            sid,
            zellij_session,
            zellij_pane_id,
            cc_pid,
        )
        # Back-fill cwd when a later hook supplies a real value. Top-level
        # message may already exist with the placeholder; if so, edit it
        # in place rather than leaving "(unknown)" forever.
        new_cwd = ev.get("cwd")
        if new_cwd and sess.cwd in ("(unknown)", "") and new_cwd != sess.cwd:
            self._reg.upsert_session(
                sid,
                new_cwd,
                sess.zellij_session,
                sess.zellij_pane_id,
                agent=sess.agent,
                matrix_room_id=sess.matrix_room_id,
                cc_pid=cc_pid,
                transcript_path=sess.transcript_path,
            )
            if sess.name and sess.matrix_thread_root:
                refreshed = self._reg.get_session(sid)
                if refreshed:
                    # Hold the task reference (RUF006) so it isn't GC'd mid-flight.
                    task = asyncio.create_task(self._edit_top_level_with_new_cwd(refreshed))
                    self._inflight_edits.add(task)
                    task.add_done_callback(self._inflight_edits.discard)
        # Self-heal: an event arriving for a session previously marked ended
        # means CC came back (auto-resume, manual restart). Flip status back
        # and re-attach the transcript reader if needed. Without this, a
        # stale session_end from an earlier exit can permanently mute the
        # session even though CC is producing fresh transcript content.
        if sess.status == "ended":
            self._reg.set_status(sid, "active")
        if sess.transcript_path:
            self._sup.attach_reader(sid, sess.transcript_path)

    async def _edit_top_level_with_new_cwd(self, sess) -> None:
        try:
            await self._matrix.edit_top_level(
                sess.matrix_thread_root,
                top_level_text(sess.name, sess.cwd, sess.status, sess.agent),
                room_id=sess.matrix_room_id,
            )
        except Exception:
            log.exception("failed to re-edit top-level after cwd backfill")


def _iso_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%SZ")


def _agent(value: object) -> str:
    agent = str(value or "claude").lower()
    if agent in {"claude", "codex", "gemini", "antigravity", "pi"}:
        return agent
    return "claude"


def _auto_registers(agent: str) -> bool:
    return agent in {"codex", "gemini", "antigravity", "pi"}


def _auto_name(agent: str, cwd: str, sid: str) -> str:
    project = PurePath(cwd).name or "session"
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", project).strip("-").lower() or "session"
    short_sid = re.sub(r"[^a-zA-Z0-9]+", "", sid)[:8] or "session"
    return f"{agent}-{slug}-{short_sid}"


def _int_or_none(value: object) -> int | None:
    if not isinstance(value, str | bytes | int | float):
        return None
    try:
        return int(value)
    except (OverflowError, TypeError, ValueError):
        return None
