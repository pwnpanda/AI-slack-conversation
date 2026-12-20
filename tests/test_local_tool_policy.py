import json
from pathlib import Path

import pytest

from slackbot.local_tool_policy import DEFAULT_AUTO_ALLOW, ToolPolicy


def test_policy_defaults_written_when_missing(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "local-llm-tools.json"

    policy = ToolPolicy.load(path)

    assert json.loads(path.read_text()) == {"auto_allow": list(DEFAULT_AUTO_ALLOW)}
    assert DEFAULT_AUTO_ALLOW == (
        "read_file",
        "file_glob_search",
        "grep_search",
        "exec_shell_command",
        "background_task",
        "write_file",
        "edit_file",
        "get_info",
        "wsl_exec",
        "windows_exec",
    )
    for name in DEFAULT_AUTO_ALLOW:
        assert policy.needs_approval(name) is False


def test_existing_file_is_respected(tmp_path: Path) -> None:
    path = tmp_path / "p.json"
    path.write_text('{"auto_allow": ["read_file"]}')

    policy = ToolPolicy.load(path)

    assert policy.needs_approval("read_file") is False
    assert policy.needs_approval("write_file") is True


def test_unknown_tool_needs_approval(tmp_path: Path) -> None:
    assert ToolPolicy.load(tmp_path / "p.json").needs_approval("mystery_tool") is True


@pytest.mark.parametrize(
    "name", ["wsl_exec_ask", "windows_exec_ask", "wsl_sudo_ask", "toolbox_install"]
)
def test_ask_tools_need_approval(tmp_path: Path, name: str) -> None:
    assert ToolPolicy.load(tmp_path / "p.json").needs_approval(name) is True


@pytest.mark.parametrize(
    "content", ["{broken", "[]", '{"auto_allow": "read_file"}', '{"auto_allow": [1]}', "{}"]
)
def test_invalid_policy_file_names_path(tmp_path: Path, content: str) -> None:
    path = tmp_path / "p.json"
    path.write_text(content)

    with pytest.raises(RuntimeError, match=str(path)):
        ToolPolicy.load(path)
