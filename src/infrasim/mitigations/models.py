"""Mitigation actions an operator (or a scenario script) can take during a run."""
from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field, model_validator


AUTO_PREFIX = "auto-"  # ids of engine-generated faults/mitigations: regenerated on replay, never stored


class MitigationType(StrEnum):
    SET_RETRIES = "set_retries"   # value = max retries (0 = circuit breaker open)
    SCALE_OUT = "scale_out"       # target capacity x value, provisioned over delay_s
    SHED_LOAD = "shed_load"       # value = fraction of traffic admitted at the edge (0-1]
    RESTART = "restart"           # target restarts (delay_s down-time) and active faults on it are cleared


class MitigationSpec(BaseModel):
    id: str = Field(pattern=r"^[A-Za-z0-9_.\-]+$")
    type: MitigationType
    at_s: float = Field(0, ge=0)
    target: str | None = None
    value: float | None = None
    delay_s: float = Field(0, ge=0, description="scale_out: provisioning time; restart: down-time (default 60 s)")

    @model_validator(mode="after")
    def _check(self) -> "MitigationSpec":
        t, v = self.type, self.value
        if t in (MitigationType.SCALE_OUT, MitigationType.RESTART) and not self.target:
            raise ValueError(f"{t.value} needs a target")
        if t is MitigationType.SET_RETRIES and (v is None or not 0 <= v <= 10 or v != int(v)):
            raise ValueError("set_retries needs an integer value 0-10")
        if t is MitigationType.SCALE_OUT and (v is None or not 0 < v <= 20):
            raise ValueError("scale_out needs a capacity factor in (0, 20]")
        if t is MitigationType.SHED_LOAD and (v is None or not 0 < v <= 1):
            raise ValueError("shed_load needs an admit fraction in (0, 1]")
        return self

    def describe(self) -> str:
        t, v = self.type, self.value
        if t is MitigationType.SET_RETRIES:
            return f"retries set to {int(v)}" + (" (circuit breaker)" if v == 0 else "")
        if t is MitigationType.SCALE_OUT:
            return f"{self.target} capacity scaling to x{v:g}" + (f" over {self.delay_s:.0f}s" if self.delay_s else "")
        if t is MitigationType.SHED_LOAD:
            return f"edge load shedding: admitting {v:.0%} of traffic"
        return f"restarting {self.target}"
