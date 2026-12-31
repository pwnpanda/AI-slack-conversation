"""Pure functions that turn structured events into Matrix message text."""

from __future__ import annotations

from typing import Any

# Matrix events have a hard size ceiling (max_request_size, server-side
# typically 64 KiB). We leave headroom for the JSON envelope, m.relates_to
# fields, agent prefix, etc. Anything past this gets chunked across multiple
# messages — never silently dropped. Single-line bodies are not chunked,
# only multi-line ones where a sane split is obvious.
_CHUNK_AT = 60_000
# tool_request is the raw JSON for the tool the agent wants to run. It can be
# enormous (entire file contents for an Edit, etc.) and would dominate the
# notification message without adding information beyond what's in the
# message line above it. Capped softly with an ellipsis hint.
_TOOL_REQUEST_CAP = 1200


def agent_label(agent: str | None) -> str:
    labels = {
        "claude": "Claude",
        "codex": "Codex",
        "gemini": "Gemini",
        "antigravity": "Antigravity",
        "pi": "Pi",
        "local": "Local",
    }
    return labels.get((agent or "claude").lower(), "Claude")


def top_level_text(
    name: str,
    cwd: str,
    status: str,
    agent: str | None = None,
    recent: bool = False,
) -> str:
    """Render a session's top-level header line.

    The label is `Provider: name` (e.g. "Claude: ftp") so mixed-provider
    per-host rooms read clearly in Element's thread list.

    `recent=True` appends a trailing 🆕 marker to highlight that the bot
    has posted into this thread within the last N seconds. The leading
    🟢/⚪ status glyph stays constant so the only visible change in
    Element's thread list is the trailing emoji appearing/disappearing.
    """
    label = agent_label(agent)
    if status == "active":
        suffix = "  🔥🆕" if recent else ""
        return f"🟢 {label}: {name}  ·  {cwd}{suffix}"
    return f"⚪ {label}: {name}  ·  {cwd}  (ended)"


def moved_top_level_text(name: str, cwd: str, agent: str | None, new_root_link: str) -> str:
    """Header for a top-level whose session moved to a new thread further down."""
    return f"⤵ {agent_label(agent)}: {name}  ·  {cwd}  (moved down: {new_root_link})"


def event_link(room_id: str, event_id: str) -> str:
    """matrix.to permalink that clients open at the event, e.g. a thread root."""
    return f"https://matrix.to/#/{room_id}/{event_id}"


def _attach_body(text: str) -> str:
    """Return *text* attached to a prefix line, preserving markdown structure.

    Single-line text follows the prefix inline. Multi-line text is separated
    by a blank line so Element's markdown renderer treats the content as its
    own block — headings, bullet lists, fenced code, etc. in CC's reply
    render as themselves rather than getting flattened into one monospaced
    code block.
    """
    if "\n" in text:
        return f"\n\n{text}"
    return f" {text}"


def _quote(text: str) -> str:
    """Markdown blockquote of *text*, so reasoning reads apart from the answer."""
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def format_event(kind: str, data: dict[str, Any]) -> str:
    prefix = f"[{agent_label(str(data.get('agent', 'claude')))}] "
    if kind == "prompt":
        return f"{prefix}👤{_attach_body(str(data.get('text', '')))}"
    if kind == "response":
        body = f"{prefix}🤖{_attach_body(str(data.get('text', '')))}"
        summary = data.get("tool_summary")
        if summary:
            body += f"\n_↳ {summary}_"
        return body
    if kind == "notification":
        msg = str(data.get("message", "")) or "waiting for input"
        tool_request = str(data.get("tool_request", "")).strip()
        ctx = str(data.get("context", "")).strip()

        parts = [f"{prefix}⏸ {msg}"]
        if tool_request:
            tr = (
                tool_request
                if len(tool_request) <= _TOOL_REQUEST_CAP
                else tool_request[:_TOOL_REQUEST_CAP] + "…"
            )
            parts.append(f"_Asking permission for:_ `{tr}`")
            parts.append("_Reply `1` to approve, `2` to deny, `3` to allow for session._")
        if ctx:
            parts.append(f"```\n{ctx}\n```")
        return "\n".join(parts)
    if kind == "thinking":
        # Always its own block: a quote marker inline after the emoji is literal text.
        return f"{prefix}💭\n\n{_quote(str(data.get('text', '')))}"
    if kind == "error":
        return f"{prefix}❌ {data.get('text', '')}"
    return f"{prefix}[{kind}] {data!r}"


def chunk_for_matrix(text: str, limit: int = _CHUNK_AT) -> list[str]:
    """Split *text* across Matrix-event-sized chunks without losing content.

    Returns a single-element list when the text is already under *limit*.
    For longer text, prefers splitting at newline boundaries; falls back
    to a hard slice if a single line is longer than *limit*. Each chunk
    after the first is prefixed with `…` so it's obvious in the thread
    that the content is a continuation.
    """
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(remaining[:cut])
        remaining = remaining[cut:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    total = len(chunks)
    return [c if i == 0 else f"…(part {i + 1}/{total})\n{c}" for i, c in enumerate(chunks)]
