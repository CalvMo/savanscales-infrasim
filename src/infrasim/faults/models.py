"""Fault specifications and their time-dependent effect on a component."""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel, Field, model_validator

from ..domain.models import ComponentKind


class FaultType(StrEnum):
    OUTAGE = "outage"
    CPU_EXHAUSTION = "cpu_exhaustion"
    MEMORY_EXHAUSTION = "memory_exhaustion"  # leak: ramps to 100% then OOM
    DISK_EXHAUSTION = "disk_exhaustion"      # fills to 100%
    DEGRADATION = "degradation"              # generic capacity loss
    LATENCY_SPIKE = "latency_spike"          # network latency
    PACKET_LOSS = "packet_loss"              # network loss


class FaultSpec(BaseModel):
    id: str
    type: FaultType
    target: str
    start_s: float = Field(0, ge=0)
    end_s: float | None = Field(None, gt=0, description="None = persists until manually recovered")
    severity: float = Field(1.0, gt=0, le=1)
    ramp_s: float = Field(0, ge=0, description="Seconds for the fault to reach full effect")
    recovery_s: float = Field(300, ge=0, description="Warm-up after the fault is cleared")
    extra_latency_ms: float = Field(250, ge=0, description="latency_spike only")

    @model_validator(mode="after")
    def _check(self) -> "FaultSpec":
        if self.end_s is not None and self.end_s <= self.start_s:
            raise ValueError("end_s must be after start_s")
        return self


class FaultGenerator(BaseModel):
    """Stochastic failure process: per target, failures arrive with exponential spacing
    (mean `mtbf_s`) and last an exponentially distributed repair time (mean `mttr_s`).

    Expanded into concrete FaultSpecs from the simulation seed, so runs stay reproducible.
    """

    id: str = Field(pattern=r"^[A-Za-z0-9_.\-]+$")
    type: FaultType
    targets: list[str] = Field(default_factory=list)
    kinds: list[ComponentKind] = Field(default_factory=list, description="Alternative to targets: every component of these kinds")
    mtbf_s: float = Field(gt=0)
    mttr_s: float = Field(gt=0)
    min_repair_s: float = Field(60, gt=0)
    start_after_s: float = Field(0, ge=0)
    severity: float = Field(1.0, gt=0, le=1)
    ramp_s: float = Field(0, ge=0)
    recovery_s: float = Field(300, ge=0)
    extra_latency_ms: float = Field(250, ge=0)

    @model_validator(mode="after")
    def _has_targets(self) -> "FaultGenerator":
        if not self.targets and not self.kinds:
            raise ValueError("generator needs targets or kinds")
        if ComponentKind.BUSINESS_SERVICE in self.kinds:
            raise ValueError("business services cannot be fault targets via kinds")
        return self


@dataclass
class FaultEffect:
    """Combined influence of faults on one component at one instant."""

    impairment: float = 0.0
    cpu_floor: float = 0.0
    memory_floor: float = 0.0
    disk_floor: float = 0.0
    extra_latency_ms: float = 0.0
    loss: float = 0.0
    warmup: float = 0.0  # 0..1 cold-start intensity while recovering

    def merge(self, other: "FaultEffect") -> None:
        self.impairment = max(self.impairment, other.impairment)
        self.cpu_floor = max(self.cpu_floor, other.cpu_floor)
        self.memory_floor = max(self.memory_floor, other.memory_floor)
        self.disk_floor = max(self.disk_floor, other.disk_floor)
        self.extra_latency_ms += other.extra_latency_ms
        self.loss = 1 - (1 - self.loss) * (1 - other.loss)
        self.warmup = max(self.warmup, other.warmup)


def _smooth(x: float, lo: float, hi: float) -> float:
    if x <= lo:
        return 0.0
    if x >= hi:
        return 1.0
    return (x - lo) / (hi - lo)


def effect_at(spec: FaultSpec, elapsed: float) -> FaultEffect:
    """Effect of an *active* fault `elapsed` seconds after it began."""
    r = 1.0 if spec.ramp_s == 0 else min(1.0, max(0.0, elapsed / spec.ramp_s))
    s = spec.severity
    match spec.type:
        case FaultType.OUTAGE:
            return FaultEffect(impairment=1.0 if s >= 0.99 else s)
        case FaultType.DEGRADATION:
            return FaultEffect(impairment=s * r, extra_latency_ms=20 * s * r)
        case FaultType.CPU_EXHAUSTION:
            floor = 60 + 40 * s * r
            return FaultEffect(impairment=0.7 * s * r, cpu_floor=floor)
        case FaultType.MEMORY_EXHAUSTION:
            # a leak keeps growing; level climbs linearly towards 100% over ramp
            level = 100.0 if spec.ramp_s == 0 else 100.0 * r
            level = max(level, 0.0)
            imp = _smooth(level, 90, 100) * s
            return FaultEffect(impairment=imp, memory_floor=level * s, cpu_floor=40 * _smooth(level, 80, 100))
        case FaultType.DISK_EXHAUSTION:
            level = 100.0 * r if spec.ramp_s else 100.0
            return FaultEffect(impairment=_smooth(level, 95, 100) * s, disk_floor=level * s)
        case FaultType.LATENCY_SPIKE:
            extra = spec.extra_latency_ms * s * r
            return FaultEffect(impairment=min(0.5, extra / (extra + 400.0)), extra_latency_ms=extra)
        case FaultType.PACKET_LOSS:
            loss = 0.5 * s * r
            return FaultEffect(impairment=0.8 * loss, loss=loss, extra_latency_ms=40 * loss)
    raise ValueError(spec.type)  # pragma: no cover
