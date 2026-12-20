import json
import os
import stat
from pathlib import Path

import pytest

from slackbot.zellij_io import CODEX_PASTE_ENTER_WINDOW_SECONDS, ZellijActuator, ZellijError


def _make_fake_zellij(
    bin_dir: Path,
    *,
    exit_code: int = 0,
    log_file: Path | None = None,
    known_sessions: tuple[str, ...] = ("main", "ai"),
) -> None:
    script = bin_dir / "zellij"
    log_path = str(log_file) if log_file else "/dev/null"
    # `list-sessions --short --no-formatting` is what _session_exists uses;
    # emit one name per line for matching. All other invocations log + exit.
    sessions_block = "\\n".join(known_sessions)
    script.write_text(
        f"""#!/usr/bin/env bash
case "$*" in
  "list-sessions --short --no-formatting"|"list-sessions -s -n"|"list-sessions -n -s")
    printf '{sessions_block}\\n'
    exit 0
    ;;
esac
echo "$@" >> {log_path}
exit {exit_code}
"""
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.mark.asyncio
async def test_deliver_targets_both_writes_to_the_requested_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "calls.log"
    _make_fake_zellij(bin_dir, log_file=log_file)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    act = ZellijActuator()
    await act.deliver(session="main", pane_id="0", text="hello world")

    calls = log_file.read_text().splitlines()
    assert calls == [
        "--session main action write-chars --pane-id 0 hello world",
        "--session main action write --pane-id 0 13",
    ]


@pytest.mark.asyncio
async def test_deliver_raises_on_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _make_fake_zellij(bin_dir, exit_code=2)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    act = ZellijActuator()
    with pytest.raises(ZellijError):
        await act.deliver(session="main", pane_id="0", text="hi")


@pytest.mark.asyncio
async def test_concurrent_deliveries_do_not_interleave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two concurrent deliver() calls must produce two complete sequences in the
    log, not interleaved — i.e. all three calls for delivery A finish before any
    of delivery B's calls run (or vice versa)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "calls.log"
    # Slow zellij so the race window is wide.
    script = bin_dir / "zellij"
    script.write_text(
        f"""#!/usr/bin/env bash
echo "$@" >> {log_file}
sleep 0.05
exit 0
"""
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    act = ZellijActuator()
    import asyncio as _aio

    await _aio.gather(
        act.deliver(session="main", pane_id="A", text="AAA"),
        act.deliver(session="main", pane_id="B", text="BBB"),
    )

    lines = log_file.read_text().splitlines()
    assert len(lines) == 4
    first_pane = "A" if "--pane-id A" in lines[0] else "B"
    other_pane = "B" if first_pane == "A" else "A"
    first_text = "AAA" if first_pane == "A" else "BBB"
    other_text = "BBB" if first_pane == "A" else "AAA"
    assert f"write-chars --pane-id {first_pane} {first_text}" in lines[0]
    assert f"write --pane-id {first_pane} 13" in lines[1]
    assert f"write-chars --pane-id {other_pane} {other_text}" in lines[2]
    assert f"write --pane-id {other_pane} 13" in lines[3]


@pytest.mark.asyncio
async def test_deliver_keys_targets_the_requested_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "calls.log"
    _make_fake_zellij(bin_dir, log_file=log_file)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    act = ZellijActuator()
    await act.deliver_keys(session="main", pane_id="7", keys=["Down", "Enter"])

    assert log_file.read_text().splitlines() == [
        "--session main action send-keys --pane-id 7 Down Enter"
    ]


@pytest.mark.asyncio
async def test_spawn_pane_rejects_empty_argv() -> None:
    act = ZellijActuator()
    with pytest.raises(ZellijError):
        await act.spawn_pane_with_command(
            session="main", command_argv=(), initial_text="/rn x", delay_seconds=0.0
        )


@pytest.mark.asyncio
async def test_spawn_pane_errors_when_target_session_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the agent-only zellij session ('ai') is not running, /new must
    fail loudly with a clear bootstrap hint rather than silently dropping
    panes into the wrong place or hanging on a missing-session error."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "calls.log"
    _make_fake_zellij(bin_dir, log_file=log_file, known_sessions=("main",))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    act = ZellijActuator()
    with pytest.raises(ZellijError) as exc_info:
        await act.spawn_pane_with_command(
            session="ai",
            command_argv=("claude",),
            initial_text="/rn x",
            delay_seconds=0.0,
        )
    msg = str(exc_info.value)
    assert "ai" in msg and "not running" in msg
    # The new-pane action must NOT have been attempted.
    assert not log_file.exists() or "new-pane" not in log_file.read_text()


@pytest.mark.asyncio
async def test_deliver_waits_out_codex_paste_window_before_enter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex's composer treats Enter within 120 ms of fast typed input as part
    of a paste and inserts a newline instead of submitting, so a reply typed
    from Matrix would sit unsent in the input box."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "times.log"
    script = bin_dir / "zellij"
    script.write_text(f'#!/usr/bin/env bash\necho "$(date +%s%N) $4" >> {log_file}\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    await ZellijActuator().deliver("main", "7", "hello")

    (typed_ns, typed_action), (enter_ns, enter_action) = (
        (int(ts), action)
        for ts, action in (line.split() for line in log_file.read_text().splitlines())
    )
    assert (typed_action, enter_action) == ("write-chars", "write")
    assert (enter_ns - typed_ns) / 1e9 > CODEX_PASTE_ENTER_WINDOW_SECONDS


def _make_spawning_zellij(bin_dir: Path, log_file: Path, *, exited: bool) -> None:
    """Fake zellij whose new pane is terminal_9, reported as exited or running."""
    pane = {"id": 9, "is_plugin": False, "exited": exited, "exit_status": 127 if exited else None}
    other = {"id": 9, "is_plugin": True, "exited": False, "exit_status": None}
    script = bin_dir / "zellij"
    script.write_text(
        f"""#!/usr/bin/env bash
case "$*" in
  "list-sessions --short --no-formatting") echo ai; exit 0 ;;
  *"list-panes"*) echo '{json.dumps([other, pane])}'; exit 0 ;;
  *"new-pane"*) echo "$@" >> {log_file}; echo terminal_9; exit 0 ;;
esac
echo "$@" >> {log_file}
"""
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


@pytest.mark.asyncio
async def test_spawn_raises_and_types_nothing_when_pane_command_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pane whose command is missing exits at once, but zellij still reports
    new-pane as successful; the bot must not report the spawn as done."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "calls.log"
    _make_spawning_zellij(bin_dir, log_file, exited=True)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    with pytest.raises(ZellijError, match=r"codex.*exited with status 127"):
        await ZellijActuator().spawn_pane_with_command(
            session="ai", command_argv=("codex",), initial_text="rn x", delay_seconds=0
        )
    assert not any("write" in line for line in log_file.read_text().splitlines())


@pytest.mark.asyncio
async def test_spawn_types_initial_text_when_pane_command_keeps_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "calls.log"
    _make_spawning_zellij(bin_dir, log_file, exited=False)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    await ZellijActuator().spawn_pane_with_command(
        session="ai", command_argv=("codex",), initial_text="rn x", delay_seconds=0
    )
    assert log_file.read_text().splitlines() == [
        f"--session ai action new-pane --cwd {Path.home()} -- codex",
        "--session ai action write-chars rn x",
        "--session ai action write 13",
    ]


@pytest.mark.asyncio
async def test_spawn_opens_pane_in_the_requested_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "calls.log"
    _make_spawning_zellij(bin_dir, log_file, exited=False)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    await ZellijActuator().spawn_pane_with_command(
        session="ai",
        command_argv=("claude", "--resume", "sid"),
        initial_text="",
        delay_seconds=0,
        cwd="/srv/project",
    )
    assert log_file.read_text().splitlines() == [
        "--session ai action new-pane --cwd /srv/project -- claude --resume sid",
    ]
