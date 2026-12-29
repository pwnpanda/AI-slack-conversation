from pathlib import Path

import pytest

from slackbot.config import load_config, resolve_windows_host


def test_load_config_full_env(env_full: None) -> None:
    cfg = load_config()
    assert cfg.matrix_homeserver == "https://matrix.example.com"
    assert cfg.matrix_user_id == "@ai-bot:matrix.example.com"
    assert cfg.matrix_access_token == "syt_test_token"
    assert cfg.matrix_device_id == "slackbot-test"
    assert cfg.matrix_default_room == "!default:matrix.example.com"
    assert cfg.room_for_agent("claude") == "!default:matrix.example.com"
    assert cfg.port == 0
    assert cfg.log_level == "WARNING"
    assert cfg.local_llm.enabled is False


def test_load_config_agent_room_overrides(env_full: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MATRIX_ROOM_ID_CODEX", "!codex:matrix.example.com")
    monkeypatch.setenv("MATRIX_ROOM_ID_GEMINI", "!gemini:matrix.example.com")
    cfg = load_config()
    assert cfg.room_for_agent("codex") == "!codex:matrix.example.com"
    assert cfg.room_for_agent("gemini") == "!gemini:matrix.example.com"
    assert cfg.room_for_agent("unknown") == "!default:matrix.example.com"


def test_load_config_missing_required_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "MATRIX_HOMESERVER",
        "MATRIX_USER_ID",
        "MATRIX_ACCESS_TOKEN",
        "MATRIX_DEVICE_ID",
        "MATRIX_ROOM_ID",
    ):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(RuntimeError, match="MATRIX_HOMESERVER"):
        load_config()


def test_load_config_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MATRIX_HOMESERVER", "https://matrix.example.com")
    monkeypatch.setenv("MATRIX_USER_ID", "@ai-bot:matrix.example.com")
    monkeypatch.setenv("MATRIX_ACCESS_TOKEN", "x")
    monkeypatch.setenv("MATRIX_DEVICE_ID", "x")
    monkeypatch.setenv("MATRIX_ROOM_ID", "!default:matrix.example.com")
    for var in (
        "SLACKBOT_PORT",
        "LOG_LEVEL",
        "SLACKBOT_DB_PATH",
        "SLACKBOT_NEW_CODEX_PANE_COMMAND",
    ):
        monkeypatch.delenv(var, raising=False)
    cfg = load_config()
    assert cfg.port == 8787
    assert cfg.log_level == "INFO"
    assert cfg.db_path.endswith("/claude-slack-bot/registry.db")
    assert cfg.local_llm.model == "qwen4-35b-a3b"
    assert cfg.local_llm.web_proxy_port == 9321
    assert cfg.new_codex_pane_command == ("codex",)
    assert cfg.new_agy_pane_command == ("agy",)
    assert cfg.new_pi_pane_command == ("pi",)


def test_load_config_overrides_codex_pane_command(
    env_full: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SLACKBOT_NEW_CODEX_PANE_COMMAND", "/opt/bin/codex --profile matrix")

    cfg = load_config()

    assert cfg.new_codex_pane_command == ("/opt/bin/codex", "--profile", "matrix")


def test_load_config_enables_local_model(env_full: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCAL_LLM_BASE_URL", "http://127.0.0.1:9322/v1")
    monkeypatch.setenv("LLAMA_API_KEY", "local-secret")
    monkeypatch.setenv("MATRIX_USER_USER_ID", "@robin:matrix.example.com")

    cfg = load_config()

    assert cfg.local_llm.enabled is True
    assert cfg.local_llm.base_url == "http://127.0.0.1:9322/v1"
    assert cfg.local_llm.api_key == "local-secret"


def test_tool_policy_path_default_and_override(
    env_full: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOCAL_LLM_TOOL_POLICY", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", "/xdg/config")
    assert load_config().local_llm.tool_policy_path == (
        "/xdg/config/claude-slack-bot/local-llm-tools.json"
    )

    monkeypatch.setenv("LOCAL_LLM_TOOL_POLICY", "/etc/tools.json")
    assert load_config().local_llm.tool_policy_path == "/etc/tools.json"


ROUTE_HEADER = "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
ROUTE_DEFAULT = "eth0\t00000000\t01A012AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
ROUTE_LOCAL = "eth0\t00A012AC\t00000000\t0001\t0\t0\t00FFFFFF\t0\t0\t0\n"


def _route_file(tmp_path: Path, body: str) -> Path:
    route = tmp_path / "route"
    route.write_text(ROUTE_HEADER + body)
    return route


def test_windows_host_replaced_by_gateway(tmp_path: Path) -> None:
    route = _route_file(tmp_path, ROUTE_LOCAL + ROUTE_DEFAULT)
    url = resolve_windows_host("http://windows-host:8081/v1", route)
    assert url == "http://172.18.160.1:8081/v1"


def test_other_hosts_unchanged(tmp_path: Path) -> None:
    route = _route_file(tmp_path, ROUTE_DEFAULT)
    assert resolve_windows_host("http://10.0.0.5:8081/v1", route) == "http://10.0.0.5:8081/v1"
    assert resolve_windows_host("http://windows-host2:1/v1", route) == "http://windows-host2:1/v1"


def test_missing_default_route_raises(tmp_path: Path) -> None:
    route = _route_file(tmp_path, ROUTE_LOCAL)
    with pytest.raises(RuntimeError, match="default route"):
        resolve_windows_host("http://windows-host:8081/v1", route)


def test_other_hosts_do_not_read_route_file(tmp_path: Path) -> None:
    missing = tmp_path / "absent"
    assert resolve_windows_host("http://localhost:8081/v1", missing) == "http://localhost:8081/v1"


def test_local_chat_requires_approver(env_full: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCAL_LLM_BASE_URL", "http://localhost:8081/v1")
    monkeypatch.setenv("LLAMA_API_KEY", "key")
    monkeypatch.delenv("MATRIX_USER_USER_ID", raising=False)
    with pytest.raises(RuntimeError, match="MATRIX_USER_USER_ID"):
        load_config()


def test_local_chat_with_approver_loads(env_full: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCAL_LLM_BASE_URL", "http://localhost:8081/v1")
    monkeypatch.setenv("LLAMA_API_KEY", "key")
    monkeypatch.setenv("MATRIX_USER_USER_ID", "@robin:matrix.example.com")
    assert load_config().local_llm.enabled is True


def test_tool_policy_path_expands_home(env_full: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", "/home/tester")
    monkeypatch.setenv("LOCAL_LLM_TOOL_POLICY", "~/.config/tools.json")

    assert load_config().local_llm.tool_policy_path == "/home/tester/.config/tools.json"
