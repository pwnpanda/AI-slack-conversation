#!/usr/bin/env python3
"""Install Slack bridge hooks into one agent's hook configuration."""

from __future__ import annotations

import argparse
import json
import shutil
import stat
from pathlib import Path
from typing import Any


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent", required=True)
    parser.add_argument("--settings", required=True)
    parser.add_argument("--hooks-dir", required=True)
    parser.add_argument(
        "--format",
        choices=("settings", "antigravity"),
        default="settings",
        help="settings: Claude/Codex/Gemini `hooks` blocks; antigravity: agy hooks.json",
    )
    parser.add_argument("events", nargs="+")
    args = parser.parse_args()

    source_dir = Path(__file__).resolve().parent
    hooks_dir = Path(args.hooks_dir).expanduser()
    settings_path = Path(args.settings).expanduser()
    event_specs = [_parse_event(event) for event in args.events]

    hooks_dir.mkdir(parents=True, exist_ok=True)
    for _event, _matcher, script_name in event_specs:
        destination = hooks_dir / script_name
        shutil.copy2(source_dir / script_name, destination)
        destination.chmod(destination.stat().st_mode | stat.S_IXUSR)

    settings = _read_json(settings_path)
    if args.format == "antigravity":
        _add_antigravity_hooks(settings, hooks_dir, event_specs)
    else:
        _add_settings_hooks(settings, settings_path, args.agent, hooks_dir, event_specs)

    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(settings, indent=2, sort_keys=True) + "\n")
    print(f"Installed {args.agent} hooks into {hooks_dir}")
    print(f"Updated {settings_path}")


def _add_antigravity_hooks(
    settings: dict[str, Any], hooks_dir: Path, event_specs: list[tuple[str, str, str]]
) -> None:
    """Antigravity's hooks.json maps a hook name to its events; owning one
    name means a reinstall replaces our entry and leaves other hooks alone."""
    settings["claude-slack-bot"] = {
        event_name: [{"type": "command", "command": str(hooks_dir / script_name)}]
        for event_name, _matcher, script_name in event_specs
    }


def _add_settings_hooks(
    settings: dict[str, Any],
    settings_path: Path,
    agent: str,
    hooks_dir: Path,
    event_specs: list[tuple[str, str, str]],
) -> None:
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise RuntimeError(f"{settings_path} has non-object hooks field")

    for event_name, matcher, script_name in event_specs:
        command = f"SLACKBOT_AGENT={agent} {hooks_dir / script_name}"
        blocks = hooks.setdefault(event_name, [])
        if not isinstance(blocks, list):
            raise RuntimeError(f"{settings_path} hooks.{event_name} is not an array")
        marker = f"/claude-slack-bot/{script_name}"
        hooks[event_name] = [
            block for block in blocks if not _block_has_command(block, command, marker)
        ]
        block: dict[str, Any] = {"hooks": [{"type": "command", "command": command}]}
        if matcher:
            block["matcher"] = matcher
        hooks[event_name].append(block)


def _parse_event(value: str) -> tuple[str, str, str]:
    """Split `EVENT[@MATCHER]:script.sh` into (event, matcher, script)."""
    try:
        event_part, script_name = value.split(":", 1)
    except ValueError as exc:
        raise RuntimeError(f"event spec must be EVENT[@MATCHER]:script.sh, got {value!r}") from exc
    event_name, _, matcher = event_part.partition("@")
    return event_name, matcher, script_name


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text())


def _block_has_command(block: Any, command: str, marker: str) -> bool:
    if not isinstance(block, dict):
        return False
    hook_list = block.get("hooks", [])
    if not isinstance(hook_list, list):
        return False
    for hook in hook_list:
        if not isinstance(hook, dict):
            continue
        existing = hook.get("command")
        if existing == command or (isinstance(existing, str) and marker in existing):
            return True
    return False


if __name__ == "__main__":
    main()
