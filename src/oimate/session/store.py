"""Append-only JSONL session persistence and resume loader."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from oimate.session.events import (
    SessionEvent,
    SessionStartEvent,
    parse_session_event,
)


def generate_session_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    suffix = secrets.token_hex(3)
    return f"{stamp}-{suffix}"


@dataclass(frozen=True)
class SessionSummary:
    session_id: str
    path: Path
    created_at: str
    workspace: str
    model: str
    event_count: int


class SessionStore:
    """Append-only JSONL log for a single OIMate session."""

    def __init__(
        self,
        sessions_dir: Path,
        session_id: str,
        *,
        existing_events: list[SessionEvent] | None = None,
    ) -> None:
        self.sessions_dir = sessions_dir
        self.session_id = session_id
        self.path = sessions_dir / f"{session_id}.jsonl"
        self.outputs_dir = sessions_dir / session_id / "outputs"
        self._events: list[SessionEvent] = list(existing_events or [])
        self._next_seq = (self._events[-1].seq + 1) if self._events else 1

    @classmethod
    def create(cls, sessions_dir: Path, session_id: str | None = None) -> SessionStore:
        sessions_dir.mkdir(parents=True, exist_ok=True)
        sid = session_id or generate_session_id()
        return cls(sessions_dir=sessions_dir, session_id=sid)

    @classmethod
    def open(cls, sessions_dir: Path, session_id: str) -> SessionStore:
        path = sessions_dir / f"{session_id}.jsonl"
        if not path.is_file():
            raise FileNotFoundError(f"Session '{session_id}' not found at {path}")
        events: list[SessionEvent] = []
        with path.open("r", encoding="utf-8") as f:
            for lineno, raw in enumerate(f, start=1):
                line = raw.strip()
                if not line:
                    continue
                try:
                    events.append(parse_session_event(line))
                except Exception as exc:
                    raise ValueError(
                        f"Corrupted event in {path} at line {lineno}: {exc}"
                    ) from exc
        if not events or not isinstance(events[0], SessionStartEvent):
            raise ValueError(f"Session file {path} does not start with a session_start event.")
        return cls(sessions_dir=sessions_dir, session_id=session_id, existing_events=events)

    @property
    def events(self) -> list[SessionEvent]:
        return list(self._events)

    def next_seq(self) -> int:
        return self._next_seq

    def append(self, event: SessionEvent) -> SessionEvent:
        """Append one event to disk immediately (append-only, never mutates prior lines)."""
        if event.seq != self._next_seq:
            raise ValueError(
                f"Expected next seq {self._next_seq}, got {event.seq} for {event.type}."
            )
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        line = event.model_dump_json()
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
        self._events.append(event)
        self._next_seq += 1
        return event


def list_sessions(sessions_dir: Path) -> list[SessionSummary]:
    """List existing sessions sorted newest-first by filename / mtime."""
    if not sessions_dir.is_dir():
        return []
    summaries: list[SessionSummary] = []
    for path in sorted(sessions_dir.glob("*.jsonl"), reverse=True):
        try:
            lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if not lines:
                continue
            first = parse_session_event(lines[0])
            if not isinstance(first, SessionStartEvent):
                continue
            summaries.append(
                SessionSummary(
                    session_id=first.session_id,
                    path=path,
                    created_at=first.ts,
                    workspace=first.workspace,
                    model=first.model,
                    event_count=len(lines),
                )
            )
        except Exception:
            continue
    return summaries
