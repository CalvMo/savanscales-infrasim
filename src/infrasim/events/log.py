"""In-memory ordered event log with fan-out to listeners."""
from __future__ import annotations

from collections.abc import Callable

from .models import Event, EventType, Severity


class EventLog:
    def __init__(self) -> None:
        self.events: list[Event] = []
        self._listeners: list[Callable[[Event], None]] = []

    def subscribe(self, fn: Callable[[Event], None]) -> None:
        self._listeners.append(fn)

    def emit(self, ts: float, severity: Severity, type: EventType, source: str, message: str,
             components: list[str] | None = None, fault_id: str | None = None) -> Event:
        ev = Event(seq=len(self.events) + 1, ts=ts, severity=severity, type=type, source=source,
                   message=message, components=components or [], fault_id=fault_id)
        self.events.append(ev)
        for fn in self._listeners:
            fn(ev)
        return ev

    def query(self, min_severity: Severity = Severity.INFO, component: str | None = None,
              since_seq: int = 0, limit: int | None = None) -> list[Event]:
        out = [e for e in self.events if e.seq > since_seq and e.severity >= min_severity
               and (component is None or component in e.components)]
        return out[-limit:] if limit else out
