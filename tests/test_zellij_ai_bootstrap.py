import os
import subprocess
from pathlib import Path


def test_bootstrap_prepends_home_bin_to_path(tmp_path: Path) -> None:
    commands = tmp_path / "commands"
    commands.mkdir()
    output = tmp_path / "path.txt"
    zellij = commands / "zellij"
    zellij.write_text('#!/bin/sh\nprintf "%s" "$PATH" > "$OUTPUT"\n')
    zellij.chmod(0o755)

    home = tmp_path / "home"
    env = os.environ | {
        "HOME": str(home),
        "OUTPUT": str(output),
        "PATH": str(commands),
    }
    result = subprocess.run(
        ["/usr/bin/bash", "systemd/zellij-ai-bootstrap.sh"],
        cwd=Path(__file__).parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert output.read_text().startswith(f"{home}/bin:")
