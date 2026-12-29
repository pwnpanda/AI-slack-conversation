"""Environment-driven configuration."""

from __future__ import annotations

import os
import shlex
import socket
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


@dataclass(frozen=True)
class LocalLlmConfig:
    """Connection and persistence settings for the optional local model."""

    base_url: str | None
    api_key: str | None
    model: str
    history_dir: str
    web_proxy_port: int
    tool_policy_path: str

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self.api_key)


@dataclass(frozen=True)
class Config:
    matrix_homeserver: str
    matrix_user_id: str
    matrix_access_token: str
    matrix_device_id: str
    matrix_default_room: str
    agent_rooms: dict[str, str]
    port: int
    db_path: str
    log_level: str
    local_llm: LocalLlmConfig
    # Per-host routing: when true (default) the daemon resolves a single
    # Matrix room named after this machine's hostname (creating it if
    # absent) and routes ALL providers on this host into it — so work vs
    # private is separated by machine, and adding/removing a daemon host
    # needs no manual room wiring. When true, agent_rooms is ignored.
    room_by_hostname: bool = True
    hostname: str = ""
    # Optional second account for posting CC-typed user prompts under the
    # human's identity instead of the bot's. When both env vars are set,
    # the bot logs in twice and routes 👤 mirrors through this account so
    # Element shows them as the user's own messages.
    matrix_user_user_id: str | None = None
    matrix_user_access_token: str | None = None
    # New-session commands spawn agent panes here and type their portable rename
    # prompts after a short delay. Override via env when the host setup differs.
    new_pane_zellij_session: str = "ai"
    new_pane_command: tuple[str, ...] = ("claude", "--dangerously-skip-permissions")
    new_codex_pane_command: tuple[str, ...] = ("codex",)
    new_agy_pane_command: tuple[str, ...] = ("agy",)
    new_pi_pane_command: tuple[str, ...] = ("pi",)
    new_pane_delay_seconds: float = 5.0

    def room_for_agent(self, agent: str) -> str:
        return self.agent_rooms.get(agent.lower(), self.matrix_default_room)


def _require(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _default_db_path() -> str:
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return str(Path(state) / "claude-slack-bot" / "registry.db")


def _default_local_history_dir() -> str:
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return str(Path(state) / "claude-slack-bot" / "local-chats")


def _default_tool_policy_path() -> str:
    config_home = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return str(Path(config_home) / "claude-slack-bot" / "local-llm-tools.json")


def _tool_policy_path() -> str:
    # Env files are not shell-expanded, so "~/.config/..." arrives literally.
    configured = os.environ.get("LOCAL_LLM_TOOL_POLICY")
    if not configured:
        return _default_tool_policy_path()
    return str(Path(configured).expanduser())


_WINDOWS_HOST_NAME = "windows-host"


def _default_gateway(route_file: Path) -> str:
    """Return the IPv4 default gateway from a /proc/net/route style file."""
    for line in route_file.read_text().splitlines()[1:]:
        fields = line.split("\t")
        if len(fields) > 2 and fields[1] == "00000000":
            octets = bytes.fromhex(fields[2])[::-1]
            return ".".join(str(octet) for octet in octets)
    raise RuntimeError(
        f"No default route in {route_file}; cannot resolve '{_WINDOWS_HOST_NAME}'. "
        "Set LOCAL_LLM_BASE_URL to the Windows host's IP address instead."
    )


def resolve_windows_host(url: str, route_file: Path = Path("/proc/net/route")) -> str:
    """Replace the host ``windows-host`` in *url* with the WSL default gateway.

    WSL2 in NAT mode reaches Windows at its default gateway, which changes on
    every boot. URLs with any other host are returned unchanged.

    Raises:
        RuntimeError: If the host is ``windows-host`` and no default route exists.
    """
    parts = urlsplit(url)
    if parts.hostname != _WINDOWS_HOST_NAME:
        return url
    gateway = _default_gateway(route_file)
    netloc = gateway if parts.port is None else f"{gateway}:{parts.port}"
    return urlunsplit(parts._replace(netloc=netloc))


def _local_llm_base_url() -> str | None:
    base_url = os.environ.get("LOCAL_LLM_BASE_URL") or None
    return resolve_windows_host(base_url) if base_url else None


def _local_llm_config() -> LocalLlmConfig:
    return LocalLlmConfig(
        base_url=_local_llm_base_url(),
        api_key=os.environ.get("LLAMA_API_KEY") or None,
        model=os.environ.get("LOCAL_LLM_MODEL", "qwen4-35b-a3b"),
        history_dir=os.environ.get("LOCAL_LLM_HISTORY_DIR") or _default_local_history_dir(),
        web_proxy_port=int(os.environ.get("LOCAL_LLM_WEB_PROXY_PORT", "9321")),
        tool_policy_path=_tool_policy_path(),
    )


def _agent_rooms() -> dict[str, str]:
    rooms: dict[str, str] = {}
    for agent in ("claude", "codex", "gemini", "antigravity", "pi"):
        room = os.environ.get(f"MATRIX_ROOM_ID_{agent.upper()}")
        if room:
            rooms[agent] = room
    return rooms


def _pane_command(env_name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.environ.get(env_name)
    if not raw:
        return default
    return tuple(shlex.split(raw))


def load_config() -> Config:
    cfg = _build_config()
    if cfg.local_llm.enabled and not cfg.matrix_user_user_id:
        raise RuntimeError(
            "Local model tool approvals need Robin's Matrix user: set MATRIX_USER_USER_ID "
            "(only that account may approve tool calls)"
        )
    return cfg


def _build_config() -> Config:
    return Config(
        matrix_homeserver=_require("MATRIX_HOMESERVER"),
        matrix_user_id=_require("MATRIX_USER_ID"),
        matrix_access_token=_require("MATRIX_ACCESS_TOKEN"),
        matrix_device_id=_require("MATRIX_DEVICE_ID"),
        matrix_default_room=_require("MATRIX_ROOM_ID"),
        agent_rooms=_agent_rooms(),
        port=int(os.environ.get("SLACKBOT_PORT", "8787")),
        db_path=os.environ.get("SLACKBOT_DB_PATH") or _default_db_path(),
        log_level=os.environ.get("LOG_LEVEL", "INFO"),
        local_llm=_local_llm_config(),
        new_pane_zellij_session=os.environ.get("SLACKBOT_NEW_PANE_ZELLIJ_SESSION", "ai"),
        new_pane_command=_pane_command(
            "SLACKBOT_NEW_PANE_COMMAND", ("claude", "--dangerously-skip-permissions")
        ),
        new_codex_pane_command=_pane_command("SLACKBOT_NEW_CODEX_PANE_COMMAND", ("codex",)),
        new_agy_pane_command=_pane_command("SLACKBOT_NEW_AGY_PANE_COMMAND", ("agy",)),
        new_pi_pane_command=_pane_command("SLACKBOT_NEW_PI_PANE_COMMAND", ("pi",)),
        new_pane_delay_seconds=float(os.environ.get("SLACKBOT_NEW_PANE_DELAY_SECONDS", "5")),
        matrix_user_user_id=os.environ.get("MATRIX_USER_USER_ID") or None,
        matrix_user_access_token=os.environ.get("MATRIX_USER_ACCESS_TOKEN") or None,
        room_by_hostname=os.environ.get("SLACKBOT_ROOM_BY_HOSTNAME", "1") not in ("0", "false", ""),
        hostname=os.environ.get("SLACKBOT_HOSTNAME") or socket.gethostname(),
    )
