"""Events: timestamped, severity-tagged records of what happened in a simulation."""
from __future__ import annotations

from enum import IntEnum, StrEnum

from pydantic import BaseModel, Field


class Severity(IntEnum):
    INFO = 0
    WARNING = 1
    MINOR = 2
    MAJOR = 3
    CRITICAL = 4

    @property
    def label(self) -> str:
        return self.name.lower()


class EventType(StrEnum):
    SIM_STARTED = "sim_started"
    SIM_COMPLETED = "sim_completed"
    FAULT_INJECTED = "fault_injected"
    FAULT_CLEARED = "fault_cleared"
    RECOVERY_COMPLETED = "recovery_completed"
    STATE_CHANGE = "state_change"
    THRESHOLD_BREACH = "threshold_breach"
    THRESHOLD_CLEARED = "threshold_cleared"
    SERVICE_IMPACT = "service_impact"
    SERVICE_RESTORED = "service_restored"
    MITIGATION_APPLIED = "mitigation_applied"
    AUTOSCALE = "autoscale"
    SLO = "slo"


class Event(BaseModel):
    seq: int = 0
    ts: float = Field(description="Simulation time in seconds")
    severity: Severity
    type: EventType
    source: str = Field(description="Emitting subsystem or component id")
    message: str
    components: list[str] = Field(default_factory=list)
    fault_id: str | None = None
