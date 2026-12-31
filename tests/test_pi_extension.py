"""Run the real pi CLI with the bridge extension against a fake daemon.

Only paths that never call a model are exercised, so no provider is needed:
`rn NAME` is answered by the extension itself. Interactive sessions are driven
through a pseudo-terminal, because only they are mirrored. Skipped when pi is
not installed.
"""

import glob
import json
import os
import pty
import re
import select
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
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


def _env(port: int, extra_env: dict[str, str] | None) -> dict[str, str]:
    assert PI_CLI is not None
    return {
        "HOME": os.environ["HOME"],
        "PATH": f"{PI_CLI.parent}:/usr/bin:/bin",
        "TERM": "xterm-256color",
        "SLACKBOT_PORT": str(port),
        "ZELLIJ_SESSION_NAME": "ai",
        "ZELLIJ_PANE_ID": "42",
        **(extra_env or {}),
    }


# pi reports a throwing handler as `Extension error (...)` on stderr, and as
# `Extension "<path>" error: ...` in the TUI.
_EXTENSION_ERROR = re.compile(r'Extension (?:error|"[^"]*"\s+error)')
_ANSI = re.compile(r"\x1b\[[0-9;?<>]*[a-zA-Z]|\x1b\][^\x07]*\x07")


def _extension_failed(output: str) -> bool:
    return bool(_EXTENSION_ERROR.search(_ANSI.sub("", output)))


def _pi_argv(*args: str) -> list[str]:
    return [str(PI_CLI), "-ne", "-e", str(EXTENSION), "--offline", "--no-session", *args]


class PiTui:
    """An interactive pi in a pseudo-terminal: type lines, read the screen bytes."""

    def __init__(self, port: int, *args: str, cwd: Path, extra_env: dict[str, str] | None) -> None:
        self._master, slave = pty.openpty()
        self.proc = subprocess.Popen(
            _pi_argv(*args),
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=_env(port, extra_env),
            cwd=cwd,
            start_new_session=True,
        )
        os.close(slave)
        self.screen = bytearray()

    def wait(self, until: Callable[[], bool], seconds: float = 30) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end and not until():
            ready, _, _ = select.select([self._master], [], [], 0.2)
            if not ready:
                continue
            try:
                self.screen.extend(os.read(self._master, 65536))
            except OSError:
                return

    def type_line(self, text: str) -> None:
        # The editor treats a write with a trailing newline as a paste.
        os.write(self._master, text.encode())
        time.sleep(0.3)
        os.write(self._master, b"\r")

    def quit(self) -> int:
        self.type_line("/quit")
        self.wait(lambda: self.proc.poll() is not None)
        if self.proc.poll() is None:
            self.proc.kill()
        os.close(self._master)
        return self.proc.wait()


def _run_tui(
    port: int,
    received: list[dict],
    *args: str,
    lines: list[str],
    cwd: Path,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, str]:
    tui = PiTui(port, *args, cwd=cwd, extra_env=extra_env)
    tui.wait(lambda: any(e["kind"] == "start" for e in received))
    time.sleep(1)  # the editor takes input a moment after session_start
    for line in lines:
        before = len(received)
        tui.type_line(line)
        tui.wait(lambda before=before: len(received) > before, seconds=5)
    code = tui.quit()
    time.sleep(0.3)
    return code, tui.screen.decode(errors="replace")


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

    code, screen = _run_tui(port, received, "--name", "preset", lines=[command], cwd=tmp_path)

    assert code == 0, screen
    assert not _extension_failed(screen)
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

    code, screen = _run_tui(port, received, "--name", "preset", lines=["/rename"], cwd=tmp_path)

    assert code == 0, screen
    assert not _extension_failed(screen)
    assert [e["kind"] for e in received] == ["start", "name", "end"]
    assert received[1]["name"] == "preset"


def test_sandbox_can_name_the_process_to_watch(
    daemon: tuple[int, list[dict]], tmp_path: Path
) -> None:
    port, received = daemon

    code, screen = _run_tui(
        port,
        received,
        lines=["rn boxed"],
        cwd=tmp_path,
        extra_env={"SLACKBOT_AGENT_PID": "4242"},
    )

    assert code == 0, screen
    assert {e["cc_pid"] for e in received} == {4242}


@pytest.mark.parametrize("mode", [["-p"], ["--mode", "json", "-p"]])
def test_runs_without_a_terminal_open_no_thread(
    daemon: tuple[int, list[dict]], tmp_path: Path, mode: list[str]
) -> None:
    """Print runs and subagents (JSON mode) cannot take a Matrix reply."""
    port, received = daemon

    result = subprocess.run(
        _pi_argv("--name", "preset", *mode, "rn renamed"),
        env=_env(port, None),
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert not _extension_failed(result.stderr)
    assert received == []


def test_pi_runs_normally_when_the_daemon_is_down(tmp_path: Path) -> None:
    unused = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = unused.server_address[1]
    unused.server_close()
    tui = PiTui(port, cwd=tmp_path, extra_env=None)
    tui.wait(lambda: False, seconds=3)
    tui.type_line("rn offline")
    tui.wait(lambda: False, seconds=1)

    code = tui.quit()

    assert code == 0
    # A failed post that escaped would also leave the ordered post chain
    # rejected, dropping every later event once the daemon is back.
    assert not _extension_failed(tui.screen.decode(errors="replace"))


# Streams one assistant turn the way llama-server sends a reasoning model's
# output: reasoning in `reasoning_content`, then the answer in `content`.
_COMPLETION_CHUNKS = [
    {"choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "They greet"}}]},
    {"choices": [{"index": 0, "delta": {"reasoning_content": " me.\n\nGreet back."}}]},
    {"choices": [{"index": 0, "delta": {"content": "Hi there!"}}]},
    {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
]

_FAKE_PROVIDER = """
export default function (pi) {
  pi.registerProvider("fake", {
    name: "Fake reasoning model",
    baseUrl: process.env.FAKE_LLM_URL,
    apiKey: "none",
    api: "openai-completions",
    models: [{
      id: "thinker", name: "Thinker", reasoning: true, input: ["text"],
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      contextWindow: 8192, maxTokens: 1024,
    }],
  });
}
"""


@pytest.fixture
def fake_llm() -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["content-length"]))
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            for chunk in _COMPLETION_CHUNKS:
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    server.shutdown()


def test_model_reasoning_is_sent_as_thinking(
    daemon: tuple[int, list[dict]], fake_llm: str, tmp_path: Path
) -> None:
    port, received = daemon
    provider = tmp_path / "fake-provider.js"
    provider.write_text(_FAKE_PROVIDER)
    project = tmp_path / "project"
    project.mkdir()
    tui = PiTui(
        port,
        "-e",
        str(provider),
        "--model",
        "fake/thinker",
        cwd=project,
        extra_env={"FAKE_LLM_URL": fake_llm},
    )
    tui.wait(lambda: any(e["kind"] == "start" for e in received))
    time.sleep(1)

    tui.type_line("hello")
    tui.wait(lambda: any(e["kind"] == "response" for e in received))
    code = tui.quit()

    screen = tui.screen.decode(errors="replace")
    assert code == 0, screen
    turn = [(e["kind"], e.get("text")) for e in received if e["kind"] in ("thinking", "response")]
    assert turn == [("thinking", "They greet me.\n\nGreet back."), ("response", "Hi there!")]
