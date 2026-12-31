"""Thin async wrapper over nio.AsyncClient for room/thread ops.

Replaces the previous Slack transport. Callers treat the returned event
IDs as opaque strings; the public method names and signatures intentionally
mirror what the rest of the daemon expects so the call sites stay flat.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from markdown_it import MarkdownIt
from nio import ErrorResponse

log = logging.getLogger(__name__)

_RELATIONS_PAGE_SIZE = 100
# Continuwuity's /relations advances only one event per page (see
# thread_event_ids), so pages ~= thread size; this caps a runaway listing.
_RELATIONS_MAX_PAGES = 5000
_RELATIONS_REQUEST_TIMEOUT_SECONDS = 30
_BRIDGED_USER_POST_KEY = "com.robinlunde.claude_slack_bot.self_post"


# CommonMark plus GitHub tables and strikethrough: the markdown agents write
# and Element renders. Unlike Python-Markdown, a table or list may follow a
# text line directly ("Thresholds:\n| a | b |"), which is how agents write
# them. `breaks` keeps single newlines as line breaks, so bot text need not
# double every newline. Raw HTML stays literal text: agent output that
# mentions `<details>` or `<!--` must show, not vanish into markup.
_MARKDOWN = MarkdownIt("commonmark", {"breaks": True, "html": False}).enable(
    ["table", "strikethrough"]
)


def _render_html(body: str) -> str:
    """Render *body* as HTML for Matrix's formatted_body field."""
    return _MARKDOWN.render(body)


def _text_content(body: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build an m.text content dict with both plain body + rendered HTML."""
    content: dict[str, Any] = {
        "msgtype": "m.text",
        "body": body,
        "format": "org.matrix.custom.html",
        "formatted_body": _render_html(body),
    }
    if extra:
        content.update(extra)
    return content


def is_bridged_user_post(content: dict[str, Any]) -> bool:
    """Return whether the bridge posted this event through the user account."""
    return content.get(_BRIDGED_USER_POST_KEY) is True


# Slack emoji-name -> Matrix Unicode glyph. Element X renders these natively.
_EMOJI_MAP: dict[str, str] = {
    "white_check_mark": "✅",
    "warning": "⚠️",
    "no_entry_sign": "\U0001f6ab",
    "x": "❌",
    "hourglass_flowing_sand": "⏳",
}


def _emoji_for(name: str) -> str:
    """Map a Slack-style emoji name to its Unicode glyph.

    Unknown names fall through unchanged: Element X will render whatever
    string we send as the reaction key, so a missing mapping degrades to
    a literal text reaction rather than a crash.
    """
    return _EMOJI_MAP.get(name, name)


class MatrixIO:
    """Post, edit, and react in Matrix rooms via nio.AsyncClient.

    Optionally holds a SECOND client logged in as the human user, used
    for 👤-mirroring CC-typed prompts so Element shows them under the
    user's own avatar/displayname instead of the bot's. When the user
    client posts, the content carries a private marker that the bot ignores.
    The resulting event_id is also reported through on_self_post as a second
    deduplication layer.
    """

    def __init__(
        self,
        client: Any,
        room_id: str,
        agent_rooms: dict[str, str] | None = None,
        user_client: Any | None = None,
        on_self_post: Callable[[str], None] | None = None,
    ) -> None:
        self._client = client
        self._room_id = room_id
        self._agent_rooms = agent_rooms or {}
        self._user_client = user_client
        self._on_self_post = on_self_post
        self._send_lock = asyncio.Lock()

    def has_user_client(self) -> bool:
        return self._user_client is not None

    def room_for_agent(self, agent: str) -> str:
        return self._agent_rooms.get(agent.lower(), self._room_id)

    def _room_or_default(self, room_id: str | None) -> str:
        return room_id or self._room_id

    def _client_for(self, as_user: bool) -> Any:
        if as_user and self._user_client is not None:
            return self._user_client
        return self._client

    def _record_self_post(self, event_id: str, posted_as_user: bool) -> None:
        if posted_as_user and self._on_self_post is not None:
            self._on_self_post(event_id)

    def _posts_as_user(self, as_user: bool) -> bool:
        return as_user and self._user_client is not None

    async def _send(
        self,
        client: Any,
        room_id: str,
        message_type: str,
        content: dict[str, Any],
    ) -> Any:
        async with self._send_lock:
            response = await client.room_send(
                room_id=room_id,
                message_type=message_type,
                content=content,
            )
        if isinstance(response, ErrorResponse):
            raise RuntimeError(f"Matrix send to {room_id} failed: {response}")
        return response

    async def post_top_level(
        self, text: str, room_id: str | None = None, as_user: bool = False
    ) -> str:
        target = self._room_or_default(room_id)
        posted_as_user = self._posts_as_user(as_user)
        extra = {_BRIDGED_USER_POST_KEY: True} if posted_as_user else None
        resp = await self._send(
            self._client_for(as_user),
            target,
            "m.room.message",
            _text_content(text, extra=extra),
        )
        self._record_self_post(str(resp.event_id), posted_as_user)
        return str(resp.event_id)

    async def post_in_thread(
        self,
        thread_root: str,
        text: str,
        room_id: str | None = None,
        as_user: bool = False,
    ) -> str:
        """Post text as a threaded reply to the root event thread_root.

        Sends both the m.thread relation (for spec-compliant clients) and
        the m.in_reply_to / is_falling_back fields so clients that do not
        understand threads still render the message as a reply.

        When as_user=True and a user_client is configured, posts from the
        human's account instead of the bot's.
        """
        target = self._room_or_default(room_id)
        posted_as_user = self._posts_as_user(as_user)
        extra: dict[str, Any] = {
            "m.relates_to": {
                "rel_type": "m.thread",
                "event_id": thread_root,
                "is_falling_back": True,
                "m.in_reply_to": {"event_id": thread_root},
            }
        }
        if posted_as_user:
            extra[_BRIDGED_USER_POST_KEY] = True
        content = _text_content(
            text,
            extra=extra,
        )
        resp = await self._send(
            self._client_for(as_user),
            target,
            "m.room.message",
            content,
        )
        self._record_self_post(str(resp.event_id), posted_as_user)
        return str(resp.event_id)

    async def edit_top_level(self, ts: str, text: str, room_id: str | None = None) -> None:
        """Edit a previously sent message via an m.replace relation.

        Per the Matrix spec, the visible body for legacy clients is
        prefixed with "* ", while m.new_content carries the replacement
        body for spec-aware clients. Both the visible and replacement
        bodies carry their own formatted HTML alongside the plain text.
        """
        target = self._room_or_default(room_id)
        rendered = _render_html(text)
        content = {
            "msgtype": "m.text",
            "body": f"* {text}",
            "format": "org.matrix.custom.html",
            "formatted_body": f"* {rendered}",
            "m.new_content": {
                "msgtype": "m.text",
                "body": text,
                "format": "org.matrix.custom.html",
                "formatted_body": rendered,
            },
            "m.relates_to": {"rel_type": "m.replace", "event_id": ts},
        }
        await self._send(self._client, target, "m.room.message", content)

    async def react(self, ts: str, emoji: str, room_id: str | None = None) -> None:
        """Post an m.reaction annotation on event ts.

        Reactions are cosmetic confirmation; never let them fail a delivery.
        """
        target = self._room_or_default(room_id)
        key = _emoji_for(emoji)
        content = {
            "m.relates_to": {
                "rel_type": "m.annotation",
                "event_id": ts,
                "key": key,
            }
        }
        try:
            await self._send(self._client, target, "m.reaction", content)
        except Exception as exc:
            log.warning("reaction %s on %s failed (non-fatal): %s", emoji, ts, exc)

    async def redact(self, room_id: str, event_id: str, reason: str = "deleted") -> None:
        """Redact a single event. The bot holds PL100 in rooms it created, so
        it can redact anyone's events (its own, the puppet's, the human's).

        nio reports failures (rate limits, missing power) as a returned error
        object rather than an exception; raise so callers see them.
        """
        async with self._send_lock:
            resp = await self._client.room_redact(room_id, event_id, reason=reason)
        if isinstance(resp, ErrorResponse):
            raise RuntimeError(f"redact {event_id} in {room_id} failed: {resp}")

    async def thread_event_ids(self, room_id: str, thread_root: str) -> list[str]:
        """Return the thread root plus every not-yet-redacted event related to
        it (m.thread children AND their reactions/edits), root last. Used to
        redact a whole thread. Paginates the /relations endpoint via REST
        since nio's relation helpers don't expose recursive relations cleanly.

        Continuwuity's next_batch moves the window back by a single event, so
        each page repeats ~99 events from the previous one. Without dedupe a
        600-event thread listed ~60000 IDs and each was redacted in turn.
        """
        import aiohttp

        base = str(self._client.homeserver).rstrip("/")
        headers = {"Authorization": f"Bearer {self._client.access_token}"}
        url = f"{base}/_matrix/client/v1/rooms/{room_id}/relations/{thread_root}"
        params = {"recurse": "true", "limit": str(_RELATIONS_PAGE_SIZE)}
        timeout = aiohttp.ClientTimeout(total=_RELATIONS_REQUEST_TIMEOUT_SECONDS)
        ids: dict[str, None] = {}  # insertion-ordered set
        already_redacted: set[str] = set()
        async with aiohttp.ClientSession(timeout=timeout) as http:
            for _ in range(_RELATIONS_MAX_PAGES):
                async with http.get(url, headers=headers, params=params) as resp:
                    if resp.status != 200:
                        body = await resp.text()
                        raise RuntimeError(
                            f"relations fetch for {thread_root} failed ({resp.status}): "
                            f"{body[:200]}"
                        )
                    data = await resp.json()
                for child in data.get("chunk", []):
                    eid = child.get("event_id")
                    if not eid:
                        continue
                    ids[eid] = None
                    if child.get("unsigned", {}).get("redacted_because"):
                        already_redacted.add(eid)
                next_batch = data.get("next_batch")
                if not next_batch or next_batch == params.get("from"):
                    break
                params["from"] = next_batch
            else:
                log.warning(
                    "relations for %s still paginating after %d pages; deleting %d found",
                    thread_root,
                    _RELATIONS_MAX_PAGES,
                    len(ids),
                )
        # Redact children first, root last, so clients don't briefly show an
        # orphaned root with dangling relations.
        children = [eid for eid in ids if eid not in already_redacted and eid != thread_root]
        return [*children, thread_root]
