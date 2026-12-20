"""File-based list of llama.cpp tools that run without asking in Matrix."""

import json
import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_AUTO_ALLOW = (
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


@dataclass(frozen=True)
class ToolPolicy:
    """Names of tools that run without approval; every other tool asks."""

    auto_allow: frozenset[str]

    @classmethod
    def load(cls, path: Path) -> "ToolPolicy":
        """Load the policy, writing the default list first when the file is missing.

        Raises:
            RuntimeError: If the file is unreadable or not ``{"auto_allow": [names]}``.
        """
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"auto_allow": list(DEFAULT_AUTO_ALLOW)}, indent=2) + "\n")
            logger.info("Wrote default tool policy to %s", path)
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Cannot read tool policy {path}: {exc}") from exc
        names = data.get("auto_allow") if isinstance(data, dict) else None
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise RuntimeError(
                f'Invalid tool policy {path}: expected {{"auto_allow": ["tool_name", ...]}}'
            )
        return cls(frozenset(names))

    def needs_approval(self, name: str) -> bool:
        return name not in self.auto_allow
