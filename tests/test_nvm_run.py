import subprocess
from pathlib import Path

NVM_RUN = Path(__file__).resolve().parent.parent / "bin" / "nvm-run"


def _fake_cli(nvm_dir: Path, version: str, name: str) -> None:
    bin_dir = nvm_dir / "versions" / "node" / version / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / name
    script.write_text(f'#!/bin/sh\necho "{version} $*"\n')
    script.chmod(0o755)


def _run(nvm_dir: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(NVM_RUN), *args],
        env={"HOME": str(nvm_dir.parent), "NVM_DIR": str(nvm_dir), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )


def test_uses_the_newest_node_that_has_the_command(tmp_path: Path) -> None:
    nvm = tmp_path / ".nvm"
    _fake_cli(nvm, "v9.0.0", "pi")
    _fake_cli(nvm, "v24.13.1", "pi")
    (nvm / "versions" / "node" / "v25.0.0" / "bin").mkdir(parents=True)  # newest, no pi

    result = _run(nvm, "pi", "--name", "audit")

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "v24.13.1 --name audit"


def test_missing_command_fails_with_a_clear_message(tmp_path: Path) -> None:
    nvm = tmp_path / ".nvm"
    _fake_cli(nvm, "v24.13.1", "codex")

    result = _run(nvm, "pi")

    assert result.returncode == 127
    assert "'pi' is not installed under any nvm Node" in result.stderr
