import json
import subprocess
from pathlib import Path


def _run_install(
    repo_root: Path,
    home: Path,
    script: str = "install.sh",
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(repo_root / "hooks" / script)],
        env={"HOME": str(home), "PATH": "/home/linuxbrew/.linuxbrew/bin:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        cwd=str(repo_root),
        check=False,
    )


def test_install_creates_settings_with_hooks(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    claude_home = tmp_path
    (claude_home / ".claude").mkdir()
    result = _run_install(repo_root, claude_home)
    assert result.returncode == 0, result.stderr
    settings = json.loads((claude_home / ".claude" / "settings.json").read_text())
    assert "hooks" in settings
    hook_blocks = settings["hooks"]
    for key in ("SessionStart", "UserPromptSubmit", "Stop", "Notification", "SessionEnd"):
        assert key in hook_blocks
        command = hook_blocks[key][-1]["hooks"][0]["command"]
        assert command.startswith("SLACKBOT_AGENT=claude ")
    for key in ("PreToolUse", "PostToolUse"):
        block = hook_blocks[key][-1]
        assert block["matcher"] == "AskUserQuestion"
        assert block["hooks"][0]["command"].endswith("/question.sh")
    installed_dir = claude_home / ".claude" / "hooks" / "claude-slack-bot"
    assert (installed_dir / "question.sh").stat().st_mode & 0o111
    assert (installed_dir / "session_start.sh").is_file()
    assert (installed_dir / "session_start.sh").stat().st_mode & 0o111


def test_install_is_idempotent(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    claude_home = tmp_path
    (claude_home / ".claude").mkdir()
    _run_install(repo_root, claude_home)
    first = (claude_home / ".claude" / "settings.json").read_text()
    _run_install(repo_root, claude_home)
    second = (claude_home / ".claude" / "settings.json").read_text()
    assert first == second


def test_install_codex_preserves_existing_hooks(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    codex_home = tmp_path
    (codex_home / ".codex").mkdir()
    (codex_home / ".codex" / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "echo existing",
                                }
                            ]
                        }
                    ]
                }
            }
        )
    )
    result = _run_install(repo_root, codex_home, "install-codex.sh")
    assert result.returncode == 0, result.stderr

    settings = json.loads((codex_home / ".codex" / "hooks.json").read_text())
    stop_commands = [
        hook["command"] for block in settings["hooks"]["Stop"] for hook in block["hooks"]
    ]
    assert "echo existing" in stop_commands
    assert any(command.startswith("SLACKBOT_AGENT=codex ") for command in stop_commands)
    assert "UserPromptSubmit" in settings["hooks"]


def test_install_gemini_uses_gemini_events(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    gemini_home = tmp_path
    (gemini_home / ".gemini").mkdir()
    result = _run_install(repo_root, gemini_home, "install-gemini.sh")
    assert result.returncode == 0, result.stderr

    settings = json.loads((gemini_home / ".gemini" / "settings.json").read_text())
    for key in ("SessionStart", "BeforeAgent", "AfterAgent", "Notification", "SessionEnd"):
        assert key in settings["hooks"]
    after_agent_command = settings["hooks"]["AfterAgent"][-1]["hooks"][0]["command"]
    assert after_agent_command.startswith("SLACKBOT_AGENT=gemini ")


def test_install_antigravity_writes_named_hook_and_keeps_others(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    hooks_file = tmp_path / ".gemini" / "config" / "hooks.json"
    hooks_file.parent.mkdir(parents=True)
    hooks_file.write_text(json.dumps({"lint": {"Stop": [{"command": "./lint.sh"}]}}))

    result = _run_install(repo_root, tmp_path, "install-antigravity.sh")
    assert result.returncode == 0, result.stderr
    first = hooks_file.read_text()
    _run_install(repo_root, tmp_path, "install-antigravity.sh")
    assert hooks_file.read_text() == first

    hooks = json.loads(first)
    assert hooks["lint"] == {"Stop": [{"command": "./lint.sh"}]}
    installed = tmp_path / ".gemini" / "hooks" / "claude-slack-bot" / "antigravity.sh"
    assert installed.stat().st_mode & 0o111
    bridge = hooks["claude-slack-bot"]
    for event in ("SessionStart", "PreInvocation"):
        assert bridge[event] == [{"type": "command", "command": str(installed)}]


def test_install_pi_copies_the_extension_and_is_idempotent(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    extensions = tmp_path / ".pi" / "agent" / "extensions"
    extensions.mkdir(parents=True)
    (extensions / "local-qwen.ts").write_text("// user's own extension\n")

    first = _run_install(repo_root, tmp_path, "install-pi.sh")
    second = _run_install(repo_root, tmp_path, "install-pi.sh")

    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    installed = extensions / "claude-slack-bot.ts"
    assert installed.read_text() == (repo_root / "hooks" / "pi" / "claude-slack-bot.ts").read_text()
    assert (extensions / "local-qwen.ts").read_text() == "// user's own extension\n"
