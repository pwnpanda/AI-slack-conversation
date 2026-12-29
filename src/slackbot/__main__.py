"""Daemon entry point. Wires supervisor, transcript readers, watchdogs."""

from __future__ import annotations

import asyncio
import logging
import signal
from pathlib import Path

from aiohttp import web
from nio import AsyncClient, ReactionEvent, RoomMessageText, SyncResponse

from slackbot import sd_notify
from slackbot.config import load_config
from slackbot.deletion import ThreadDeleter
from slackbot.handlers import EventHandlers
from slackbot.local_chat import LocalChatManager
from slackbot.local_chat_store import LocalChatStore
from slackbot.local_llm_client import LocalLlamaClient
from slackbot.local_llm_proxy import LocalLlmProxy
from slackbot.local_tool_output import DEFAULT_HOST_DIR, ToolOutputStore
from slackbot.local_tool_policy import ToolPolicy
from slackbot.logging_setup import configure as configure_logging
from slackbot.matrix_commands import HELP_TEXT, MatrixCommandHandler, is_help_command
from slackbot.matrix_io import MatrixIO, is_bridged_user_post
from slackbot.matrix_rooms import belongs_to_other_host, ensure_joined, resolve_host_room
from slackbot.registry import Registry
from slackbot.reply_router import ReplyRouter
from slackbot.server import make_app
from slackbot.supervisor import Supervisor
from slackbot.zellij_io import ZellijActuator

log = logging.getLogger("slackbot.main")

_READER_POLL_INTERVAL = 0.5
_REAPER_INTERVAL = 30.0
_DEAD_SESSION_SWEEP_INTERVAL = 300.0
_WATCHDOG_INTERVAL = 60.0
# Reacting with 🗑️ on a thread's top-level deletes the thread. Accept both
# the emoji-presentation (VS16) and plain codepoint forms clients may send.
_DELETE_EMOJI = {"\U0001f5d1️", "\U0001f5d1"}
# Registry key holding the Matrix sync cursor between daemon runs.
_SYNC_TOKEN_KEY = "matrix_sync_token"


async def reader_pump(supervisor: Supervisor) -> None:
    while True:
        try:
            await supervisor.pump_readers()
        except Exception:
            log.exception("reader pump iteration failed")
        await asyncio.sleep(_READER_POLL_INTERVAL)


async def reaper(supervisor: Supervisor) -> None:
    while True:
        try:
            await supervisor.reap_once()
        except Exception:
            log.exception("reaper iteration failed")
        await asyncio.sleep(_REAPER_INTERVAL)


async def dead_session_sweeper(handlers: EventHandlers) -> None:
    while True:
        await asyncio.sleep(_DEAD_SESSION_SWEEP_INTERVAL)
        try:
            await handlers.end_dead_sessions()
        except Exception:
            log.exception("dead-session sweep failed")


async def watchdog_heartbeat() -> None:
    while True:
        await asyncio.sleep(_WATCHDOG_INTERVAL)
        sd_notify.watchdog()


def route_local_reply(
    local_chat: LocalChatManager | None, room_id: str, thread_root: str, text: str, sender: str
) -> bool:
    """Send a thread reply to the local chat when it owns the thread; True if handled."""
    if local_chat is None or not local_chat.is_conversation(room_id, thread_root):
        return False
    local_chat.reply_background(room_id, thread_root, text, sender)
    return True


def delete_thread_if_allowed(
    local_chat: LocalChatManager | None,
    deleter: ThreadDeleter,
    room_id: str,
    thread_root: str,
    sender: str,
) -> bool:
    """Delete a thread; only the approver may delete a local one. True if deleting."""
    if local_chat is not None and local_chat.is_conversation(room_id, thread_root):
        if not local_chat.is_approver(sender):
            log.warning("ignoring delete of local thread %s from %s", thread_root, sender)
            return False
        local_chat.delete(room_id, thread_root)
    deleter.start(room_id, thread_root)
    return True


async def amain() -> None:
    cfg = load_config()
    configure_logging(cfg.log_level)
    log.info(
        "starting claude-slack-bot port=%d default_room=%s",
        cfg.port,
        cfg.matrix_default_room,
    )

    reg = Registry(cfg.db_path)
    reg.open()

    client = AsyncClient(
        cfg.matrix_homeserver,
        cfg.matrix_user_id,
        device_id=cfg.matrix_device_id,
    )
    # A single-user bot does not need libolm/store state for v1 — we just
    # set the access token directly and let sync_forever handle reconnects.
    client.access_token = cfg.matrix_access_token
    client.user_id = cfg.matrix_user_id
    client.device_id = cfg.matrix_device_id

    # Optional second client logged in as the human, used for posting CC-typed
    # prompts under the user's identity. When configured, the bot will keep
    # two access tokens active and route 👤 mirrors via this client.
    user_client = None
    if cfg.matrix_user_user_id and cfg.matrix_user_access_token:
        user_client = AsyncClient(cfg.matrix_homeserver, cfg.matrix_user_user_id)
        user_client.access_token = cfg.matrix_user_access_token
        user_client.user_id = cfg.matrix_user_user_id
        log.info("user-account mirroring enabled (puppet user=%s)", cfg.matrix_user_user_id)

    # Dedupe by Matrix event_id so the callback actuates each message once.
    # User-account mirrors also carry a content marker because their sync
    # event can arrive before room_send returns the event_id.
    delivered_event_ids: set[str] = set()
    _DEDUPE_CAP = 4096

    def _remember_self_post(event_id: str) -> None:
        delivered_event_ids.add(event_id)
        if len(delivered_event_ids) > _DEDUPE_CAP:
            for x in list(delivered_event_ids)[: _DEDUPE_CAP // 2]:
                delivered_event_ids.discard(x)

    # Per-host routing: resolve (or create) a room named after this machine's
    # hostname and send every provider there, so work/private separate by
    # host. Falls back to the static default + per-agent rooms when disabled.
    default_room = cfg.matrix_default_room
    agent_rooms = cfg.agent_rooms
    if cfg.room_by_hostname:
        default_room = await resolve_host_room(
            cfg.matrix_homeserver,
            cfg.matrix_access_token,
            cfg.hostname,
            cfg.matrix_user_user_id,
        )
        agent_rooms = {}  # all providers share the host room
        log.info("per-host routing: %s -> %s", cfg.hostname, default_room)
        # Sessions pin their room at creation, so anything created before
        # per-host routing would keep posting to its old room forever.
        moved = reg.repoint_active_sessions(default_room)
        if moved:
            log.info("repointed %d active session(s) into %s", moved, default_room)
        # The puppet human must be a member to post prompt mirrors.
        if cfg.matrix_user_access_token:
            await ensure_joined(cfg.matrix_homeserver, cfg.matrix_user_access_token, default_room)

    matrix_io = MatrixIO(
        client,
        default_room,
        agent_rooms,
        user_client=user_client,
        on_self_post=_remember_self_post,
    )
    local_chat = None
    local_proxy_runner = None
    tool_outputs = ToolOutputStore(DEFAULT_HOST_DIR)
    if cfg.local_llm.enabled:
        if (
            cfg.local_llm.base_url is None
            or cfg.local_llm.api_key is None
            or cfg.matrix_user_user_id is None
        ):
            raise RuntimeError("Local model configuration is incomplete")
        local_chat = LocalChatManager(
            client=LocalLlamaClient(
                cfg.local_llm.base_url,
                cfg.local_llm.api_key,
                cfg.local_llm.model,
            ),
            store=LocalChatStore(cfg.local_llm.history_dir),
            matrix=matrix_io,
            policy=ToolPolicy.load(Path(cfg.local_llm.tool_policy_path)),
            approver=cfg.matrix_user_user_id,
            tool_outputs=tool_outputs,
        )
        log.info("local model Matrix chat enabled: %s", cfg.local_llm.base_url)
    actuator = ZellijActuator()
    supervisor = Supervisor(reg=reg, matrix=matrix_io, actuator=actuator)
    handlers = EventHandlers(reg, supervisor, matrix_io)
    router = ReplyRouter(reg=reg, supervisor=supervisor, matrix=matrix_io)
    commands = MatrixCommandHandler(
        reg=reg,
        matrix=matrix_io,
        actuator=actuator,
        zellij_session=cfg.new_pane_zellij_session,
        new_pane_command=cfg.new_pane_command,
        new_codex_pane_command=cfg.new_codex_pane_command,
        new_agy_pane_command=cfg.new_agy_pane_command,
        new_pi_pane_command=cfg.new_pi_pane_command,
        new_pane_delay_seconds=cfg.new_pane_delay_seconds,
        local_chat=local_chat,
    )
    deleter = ThreadDeleter(matrix_io, reg)

    loop = asyncio.get_running_loop()

    # Resume the sync cursor the previous daemon stored, so a restart neither
    # replays room history nor drops replies sent while we were down. This
    # matters because prompt mirrors are posted through the user-puppet
    # account: they arrive back as the *human's* messages, so the
    # `event.sender == client.user_id` guard below does not filter them, and
    # `delivered_event_ids` starts empty on every restart. Without a cursor,
    # the first sync returns the whole visible timeline and every past reply
    # (ours included) gets retyped into the pane.
    stored_sync_token = reg.get_meta(_SYNC_TOKEN_KEY)
    if stored_sync_token:
        client.next_batch = stored_sync_token
    # With no stored cursor there is nothing to resume from, so the first sync
    # is history rather than new traffic. nio runs event callbacks while
    # handling the sync and response callbacks afterwards, so this flag flips
    # only once that first batch has been skipped.
    backlog_consumed = bool(stored_sync_token)

    async def handle_thread_reply(
        room_id: str, thread_root: str, text: str, event_id: str, sender: str
    ) -> None:
        if event_id in delivered_event_ids:
            return
        _remember_self_post(event_id)
        if text.strip().lower() in ("/del", "/delete"):
            delete_thread_if_allowed(local_chat, deleter, room_id, thread_root, sender)
            return
        if is_help_command(text):
            # Answer in the thread instead of typing "/help" into the agent's pane.
            await matrix_io.post_in_thread(thread_root, HELP_TEXT, room_id=room_id)
            return
        if route_local_reply(local_chat, room_id, thread_root, text, sender):
            return
        log.info(
            "thread reply received: room=%s thread_root=%s event_id=%s len=%d",
            room_id,
            thread_root,
            event_id,
            len(text),
        )
        await router.on_reply(room_id=room_id, thread_root=thread_root, text=text, msg_ts=event_id)

    async def on_room_message(room, event) -> None:
        sd_notify.watchdog()
        if not backlog_consumed:
            return  # first-ever sync: room history, not traffic to act on
        if belongs_to_other_host(room.room_id, default_room, cfg.room_by_hostname):
            return
        if event.sender == client.user_id:
            return  # @ai-bot's own post echoed back by sync
        if event.event_id in delivered_event_ids:
            return  # something we posted (e.g. as the user puppet) coming back via sync
        content = event.source.get("content", {}) if hasattr(event, "source") else {}
        if is_bridged_user_post(content):
            _remember_self_post(event.event_id)
            return
        relates = content.get("m.relates_to") or {}
        text = getattr(event, "body", "") or content.get("body", "")
        # Top-level (non-threaded) messages may carry slash commands.
        if relates.get("rel_type") != "m.thread":
            await commands.maybe_handle(
                room_id=room.room_id, text=text, msg_ts=event.event_id, sender=event.sender
            )
            return
        thread_root = relates.get("event_id")
        if not thread_root:
            return
        await handle_thread_reply(room.room_id, thread_root, text, event.event_id, event.sender)

    async def on_reaction(room, event) -> None:
        # 🗑️ on a thread's top-level message → delete the whole thread.
        sd_notify.watchdog()
        if not backlog_consumed:
            return
        if belongs_to_other_host(room.room_id, default_room, cfg.room_by_hostname):
            return
        if event.sender == client.user_id:
            return
        relates = event.source.get("content", {}).get("m.relates_to", {}) or {}
        if relates.get("rel_type") != "m.annotation":
            return
        if relates.get("key") not in _DELETE_EMOJI:
            return
        target = relates.get("event_id")
        if not target:
            return
        sess = reg.get_session_by_matrix_thread(target, room.room_id)
        is_local = local_chat is not None and local_chat.is_conversation(room.room_id, target)
        if sess is None and not is_local:
            return  # reaction on some non-thread-root event; ignore
        delete_thread_if_allowed(local_chat, deleter, room.room_id, target, event.sender)

    def _on_sync(response) -> None:
        nonlocal backlog_consumed
        sd_notify.watchdog()
        backlog_consumed = True
        if getattr(response, "next_batch", None):
            reg.set_meta(_SYNC_TOKEN_KEY, response.next_batch)

    client.add_event_callback(on_room_message, RoomMessageText)
    client.add_event_callback(on_reaction, ReactionEvent)
    # matrix-nio's annotation incorrectly declares a coroutine object here;
    # runtime accepts this callback function and existing tests exercise it.
    client.add_response_callback(_on_sync, SyncResponse)  # ty: ignore[invalid-argument-type]

    http_app = make_app(handlers)
    http_runner = web.AppRunner(http_app)
    await http_runner.setup()
    http_site = web.TCPSite(http_runner, "127.0.0.1", cfg.port)
    await http_site.start()
    log.info("http event endpoint listening on 127.0.0.1:%d", cfg.port)
    if local_chat is not None and cfg.local_llm.base_url is not None:
        local_proxy = LocalLlmProxy(
            cfg.local_llm.base_url,
            local_chat.web_mirror,
            default_room,
            tool_outputs=tool_outputs,
        )
        local_proxy_runner = web.AppRunner(local_proxy.make_app())
        await local_proxy_runner.setup()
        local_proxy_site = web.TCPSite(
            local_proxy_runner,
            "127.0.0.1",
            cfg.local_llm.web_proxy_port,
        )
        await local_proxy_site.start()
        log.info(
            "local model web proxy listening on 127.0.0.1:%d",
            cfg.local_llm.web_proxy_port,
        )

    # End sessions whose agent exited while no end hook fired, so the loop
    # below does not re-attach readers for them.
    try:
        await handlers.end_dead_sessions()
    except Exception:
        log.exception("dead-session sweep failed at startup")

    # Re-attach transcript readers for sessions that the previous daemon instance
    # was already watching. Without this, a daemon restart would leave existing CC
    # sessions un-mirrored until they fire SessionStart again (which only happens
    # when CC itself restarts).
    rows = reg.list_active_with_transcript()
    for row in rows:
        if row.transcript_path:
            start_offset = reg.get_transcript_offset(row.cc_session_id)
            supervisor.attach_reader(
                row.cc_session_id, row.transcript_path, start_offset=start_offset
            )
            await supervisor.get_or_create(row.cc_session_id)
    if rows:
        log.info("re-attached %d transcript readers on startup", len(rows))

    if local_chat is not None:
        await local_chat.cancel_stale_approvals()

    sd_notify.ready()

    stop_event = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    tasks: list[asyncio.Task] = []
    # sync_forever does its own retry on transient errors; HTTP failures bubble
    # up and crash the task, which is the desired behaviour — Restart=on-failure
    # gives us a clean restart with no lingering state.
    tasks.append(asyncio.create_task(client.sync_forever(timeout=30000, full_state=False)))
    tasks.append(asyncio.create_task(reader_pump(supervisor)))
    tasks.append(asyncio.create_task(reaper(supervisor)))
    tasks.append(asyncio.create_task(dead_session_sweeper(handlers)))
    tasks.append(asyncio.create_task(watchdog_heartbeat()))

    try:
        await stop_event.wait()
    finally:
        log.info("shutting down")
        for t in tasks:
            t.cancel()
        deleter.cancel_all()
        if local_chat is not None:
            await local_chat.shutdown()
        await supervisor.shutdown()
        await client.close()
        if user_client is not None:
            await user_client.close()
        await http_runner.cleanup()
        if local_proxy_runner is not None:
            await local_proxy_runner.cleanup()
        reg.close()


def main() -> None:
    asyncio.run(amain())


if __name__ == "__main__":
    main()
