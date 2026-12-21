"""Resolve a Codex conversation to the Zellij pane that owns its TUI."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

_PROC = Path("/proc")
_MAX_START_DELTA_SECONDS = 5.0
_AMBIGUOUS_DELTA_SECONDS = 1.0


@dataclass(frozen=True)
class CodexRoute:
    """A live Codex TUI and its Zellij destination."""

    zellij_session: str
    zellij_pane_id: str
    pid: int


CodexRouteResolver = Callable[[str, str, str | None], CodexRoute | None]


@dataclass(frozen=True)
class _SessionMetadata:
    cwd: str
    started_at: float | None


@dataclass(frozen=True)
class _Candidate:
    route: CodexRoute
    started_at: float | None


def resolve_codex_route(
    session_id: str,
    cwd: str,
    transcript_path: str | None,
    *,
    proc_root: Path = _PROC,
) -> CodexRoute | None:
    """Find the Codex TUI process that owns a conversation.

    Codex command hooks run under a shared app-server process. The hook
    process therefore cannot supply the terminal process ID or Zellij pane.
    This resolver finds TUI processes with the conversation working directory.
    It uses the transcript start time when more than one TUI shares that path.

    Args:
        session_id: Codex conversation identifier.
        cwd: Working directory from the hook or registry.
        transcript_path: Codex rollout file for the conversation.
        proc_root: Process filesystem root. Tests supply a temporary directory.

    Returns:
        The unique matching route, or ``None`` when routing is ambiguous.
    """
    metadata = _read_session_metadata(session_id, transcript_path)
    if transcript_path and metadata is None:
        return None
    expected_cwd = metadata.cwd if metadata is not None else cwd
    candidates = _find_candidates(expected_cwd, proc_root)
    if len(candidates) == 1:
        return candidates[0].route
    if len(candidates) < 2 or metadata is None or metadata.started_at is None:
        return None

    ranked = sorted(
        (
            (abs(candidate.started_at - metadata.started_at), candidate)
            for candidate in candidates
            if candidate.started_at is not None
        ),
        key=lambda item: item[0],
    )
    if not ranked or ranked[0][0] > _MAX_START_DELTA_SECONDS:
        return None
    if len(ranked) > 1 and ranked[1][0] - ranked[0][0] < _AMBIGUOUS_DELTA_SECONDS:
        return None
    return ranked[0][1].route


def _read_session_metadata(session_id: str, transcript_path: str | None) -> _SessionMetadata | None:
    if not transcript_path:
        return None
    try:
        with Path(transcript_path).open(encoding="utf-8") as transcript:
            record = json.loads(transcript.readline())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict) or payload.get("id") != session_id:
        return None
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return None
    timestamp = payload.get("timestamp") or record.get("timestamp")
    return _SessionMetadata(cwd=os.path.realpath(cwd), started_at=_parse_timestamp(timestamp))


def _parse_timestamp(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _find_candidates(cwd: str, proc_root: Path) -> list[_Candidate]:
    boot_time = _boot_time(proc_root)
    clock_ticks = os.sysconf("SC_CLK_TCK")
    candidates: list[_Candidate] = []
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return candidates
    for entry in entries:
        if not entry.name.isdigit():
            continue
        candidate = _read_candidate(entry, os.path.realpath(cwd), boot_time, clock_ticks)
        if candidate is not None:
            candidates.append(candidate)
    return candidates


def _read_candidate(
    process_dir: Path,
    cwd: str,
    boot_time: float | None,
    clock_ticks: int,
) -> _Candidate | None:
    try:
        argv = (process_dir / "cmdline").read_bytes().rstrip(b"\x00").split(b"\x00")
        process_cwd = os.path.realpath(process_dir / "cwd")
        environment = _read_environment(process_dir / "environ")
    except (OSError, UnicodeDecodeError):
        return None
    if not argv or Path(os.fsdecode(argv[0])).name != "codex":
        return None
    if len(argv) > 1 and argv[1] in {b"app-server", b"app-server-daemon"}:
        return None
    if process_cwd != cwd:
        return None
    zellij_session = environment.get("ZELLIJ_SESSION_NAME")
    zellij_pane_id = environment.get("ZELLIJ_PANE_ID")
    if not zellij_session or not zellij_pane_id:
        return None
    pid = int(process_dir.name)
    route = CodexRoute(zellij_session=zellij_session, zellij_pane_id=zellij_pane_id, pid=pid)
    return _Candidate(
        route=route, started_at=_process_started_at(process_dir, boot_time, clock_ticks)
    )


def _read_environment(path: Path) -> dict[str, str]:
    fields = path.read_bytes().rstrip(b"\x00").split(b"\x00")
    environment: dict[str, str] = {}
    for field in fields:
        key, separator, value = field.partition(b"=")
        if separator:
            environment[os.fsdecode(key)] = os.fsdecode(value)
    return environment


def _boot_time(proc_root: Path) -> float | None:
    try:
        for line in (proc_root / "stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def _process_started_at(
    process_dir: Path, boot_time: float | None, clock_ticks: int
) -> float | None:
    if boot_time is None:
        return None
    try:
        fields = (process_dir / "stat").read_text().rsplit(")", 1)[1].split()
        start_ticks = int(fields[19])
    except (OSError, ValueError, IndexError):
        return None
    return boot_time + (start_ticks / clock_ticks)
