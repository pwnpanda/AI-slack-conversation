import json
import os
from datetime import UTC, datetime
from pathlib import Path

from slackbot.codex_route import resolve_codex_route

_BOOT_TIME = 1_000


def _write_process(
    proc_root: Path,
    pid: int,
    cwd: Path,
    pane_id: str,
    started_at: float,
    *,
    command: tuple[str, ...] = ("/usr/bin/codex",),
) -> None:
    process_dir = proc_root / str(pid)
    process_dir.mkdir()
    (process_dir / "cmdline").write_bytes(
        b"\x00".join(os.fsencode(arg) for arg in command) + b"\x00"
    )
    (process_dir / "environ").write_bytes(
        f"ZELLIJ_SESSION_NAME=main\0ZELLIJ_PANE_ID={pane_id}\0".encode()
    )
    (process_dir / "cwd").symlink_to(cwd, target_is_directory=True)
    clock_ticks = os.sysconf("SC_CLK_TCK")
    start_ticks = round((started_at - _BOOT_TIME) * clock_ticks)
    fields = ["S", *(["0"] * 18), str(start_ticks)]
    (process_dir / "stat").write_text(f"{pid} (codex) {' '.join(fields)}\n")


def _write_transcript(path: Path, session_id: str, cwd: Path, started_at: float) -> None:
    timestamp = datetime.fromtimestamp(started_at, tz=UTC).isoformat().replace("+00:00", "Z")
    record = {
        "type": "session_meta",
        "payload": {
            "id": session_id,
            "cwd": str(cwd),
            "timestamp": timestamp,
        },
    }
    path.write_text(json.dumps(record) + "\n")


def _proc_root(tmp_path: Path) -> Path:
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    (proc_root / "stat").write_text(f"btime {_BOOT_TIME}\n")
    return proc_root


def test_resolver_ignores_shared_app_server(tmp_path: Path) -> None:
    proc_root = _proc_root(tmp_path)
    cwd = tmp_path / "repo"
    cwd.mkdir()
    _write_process(
        proc_root,
        100,
        cwd,
        "3",
        1_010,
        command=("/usr/bin/codex", "app-server", "--managed-daemon"),
    )
    _write_process(proc_root, 200, cwd, "11", 1_011)

    route = resolve_codex_route("s1", str(cwd), None, proc_root=proc_root)

    assert route is not None
    assert (route.pid, route.zellij_session, route.zellij_pane_id) == (200, "main", "11")


def test_resolver_uses_session_start_time_for_shared_cwd(tmp_path: Path) -> None:
    proc_root = _proc_root(tmp_path)
    cwd = tmp_path / "repo"
    cwd.mkdir()
    _write_process(proc_root, 200, cwd, "3", 1_010)
    _write_process(proc_root, 300, cwd, "11", 1_020)
    transcript = tmp_path / "rollout.jsonl"
    _write_transcript(transcript, "s2", cwd, 1_020.2)

    route = resolve_codex_route("s2", str(cwd), str(transcript), proc_root=proc_root)

    assert route is not None
    assert (route.pid, route.zellij_pane_id) == (300, "11")


def test_resolver_rejects_ambiguous_processes(tmp_path: Path) -> None:
    proc_root = _proc_root(tmp_path)
    cwd = tmp_path / "repo"
    cwd.mkdir()
    _write_process(proc_root, 200, cwd, "3", 1_020.0)
    _write_process(proc_root, 300, cwd, "11", 1_020.5)
    transcript = tmp_path / "rollout.jsonl"
    _write_transcript(transcript, "s3", cwd, 1_020.2)

    route = resolve_codex_route("s3", str(cwd), str(transcript), proc_root=proc_root)

    assert route is None


def test_resolver_rejects_a_transcript_for_another_session(tmp_path: Path) -> None:
    proc_root = _proc_root(tmp_path)
    cwd = tmp_path / "repo"
    cwd.mkdir()
    _write_process(proc_root, 200, cwd, "7", 1_020)
    transcript = tmp_path / "rollout.jsonl"
    _write_transcript(transcript, "other", cwd, 1_020)

    route = resolve_codex_route("s4", str(cwd), str(transcript), proc_root=proc_root)

    assert route is None
