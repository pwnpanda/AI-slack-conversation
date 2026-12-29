"""Run the real pi CLI with the bridge extension against a fake daemon.

Only paths that never call a model are exercised, so no provider is needed:
`rn NAME` is answered by the extension itself. Skipped when pi is not installed.
"""

import glob
import json
import os
import shutil
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

EXTENSION = Path(__file__).resolve().parent.parent / "hooks" / "pi" / "claude-slack-bot.ts"


def _pi_cli() -> Path | None:
    # Where pi-box is installed, `pi` is sandboxed and cannot load an extension
    # from here; `piraw` is the plain CLI.
    found = shutil.which("piraw") or shutil.which("pi")
    if found:
        return Path(found)
    candidates = sorted(glob.glob(str(Path.home() / ".nvm/versions/node/v*/bin/pi")))
    return Path(candidates[-1]) if candidates else None


PI_CLI = _pi_cli()
pytestmark = pytest.mark.skipif(PI_CLI is None, reason="pi CLI not installed")


@pytest.fixture
def daemon() -> Iterator[tuple[int, list[dict]]]:
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["content-length"]))
            received.append(json.loads(body))
            self.send_response(204)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], received
    server.shutdown()


def _run_pi(
    port: int, *args: str, cwd: Path, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    assert PI_CLI is not None
    env = {
        "HOME": os.environ["HOME"],
        "PATH": f"{PI_CLI.parent}:/usr/bin:/bin",
        "SLACKBOT_PORT": str(port),
        "ZELLIJ_SESSION_NAME": "ai",
        "ZELLIJ_PANE_ID": "42",
        **(extra_env or {}),
    }
    return subprocess.run(
        [str(PI_CLI), "-ne", "-e", str(EXTENSION), "--offline", "--no-session", *args],
        env=env,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize(
    ("command", "name"),
    [
        ("rn renamed", "renamed"),
        ("/rename renamed", "renamed"),
        ("/rename renamed with spaces", "renamed with spaces"),
    ],
)
def test_rn_renames_without_reaching_the_model(
    daemon: tuple[int, list[dict]], tmp_path: Path, command: str, name: str
) -> None:
    port, received = daemon

    result = _run_pi(port, "--name", "preset", "-p", command, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Extension error" not in result.stderr
    assert [e["kind"] for e in received] == ["start", "name", "name", "end"]
    assert [e.get("name") for e in received if e["kind"] == "name"] == ["preset", name]
    start = received[0]
    assert start["agent"] == "pi"
    assert start["cwd"] == str(tmp_path)
    assert start["zellij_session"] == "ai"
    assert start["zellij_pane_id"] == "42"
    assert isinstance(start["cc_pid"], int)
    assert len({e["session_id"] for e in received}) == 1


def test_rename_without_arguments_keeps_the_current_name(
    daemon: tuple[int, list[dict]], tmp_path: Path
) -> None:
    port, received = daemon

    result = _run_pi(port, "--name", "preset", "-p", "/rename", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Extension error" not in result.stderr
    assert [e["kind"] for e in received] == ["start", "name", "end"]
    assert received[1]["name"] == "preset"


def test_sandbox_can_name_the_process_to_watch(
    daemon: tuple[int, list[dict]], tmp_path: Path
) -> None:
    port, received = daemon

    result = _run_pi(port, "-p", "rn boxed", cwd=tmp_path, extra_env={"SLACKBOT_AGENT_PID": "4242"})

    assert result.returncode == 0, result.stderr
    assert {e["cc_pid"] for e in received} == {4242}


def test_pi_runs_normally_when_the_daemon_is_down(tmp_path: Path) -> None:
    unused = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = unused.server_address[1]
    unused.server_close()

    result = _run_pi(port, "-p", "rn offline", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    # A failed post that escaped would also leave the ordered post chain
    # rejected, dropping every later event once the daemon is back.
    assert "Extension error" not in result.stderr
