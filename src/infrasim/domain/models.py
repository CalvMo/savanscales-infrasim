"""Domain models: infrastructure components, dependencies and topology definitions."""
from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field, field_validator, model_validator


class ComponentKind(StrEnum):
    SERVER = "server"
    NETWORK_DEVICE = "network_device"
    DATABASE = "database"
    STORAGE = "storage"
    APPLICATION = "application"
    BUSINESS_SERVICE = "business_service"


class HealthStatus(StrEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    DOWN = "down"


class DependencyKind(StrEnum):
    HARD = "hard"  # dependent cannot function without it
    SOFT = "soft"  # dependent runs degraded without it


class Baseline(BaseModel):
    """Steady-state operating profile of a component at load factor 1.0."""

    cpu_pct: float = Field(35, ge=0, le=100)
    memory_pct: float = Field(50, ge=0, le=100)
    disk_pct: float = Field(40, ge=0, le=100)
    network_mbps: float = Field(100, ge=0)
    latency_ms: float = Field(5, gt=0)
    throughput_rps: float = Field(200, ge=0)
    disk_growth_pct_per_day: float = Field(0.2, ge=0)
    capacity_rps: float | None = Field(None, gt=0, description="Max sustainable request rate; defaults to headroom x throughput")


# Default capacity as a multiple of baseline throughput (business services are pass-through: no capacity).
CAPACITY_HEADROOM: dict[ComponentKind, float] = {
    ComponentKind.SERVER: 2.5, ComponentKind.NETWORK_DEVICE: 3.0, ComponentKind.DATABASE: 2.2,
    ComponentKind.STORAGE: 3.0, ComponentKind.APPLICATION: 2.5,
}


# Sensible per-kind defaults so topologies stay terse.
KIND_BASELINES: dict[ComponentKind, Baseline] = {
    ComponentKind.SERVER: Baseline(cpu_pct=35, memory_pct=55, disk_pct=40, network_mbps=120, latency_ms=3, throughput_rps=400),
    ComponentKind.NETWORK_DEVICE: Baseline(cpu_pct=15, memory_pct=30, disk_pct=10, network_mbps=2000, latency_ms=0.5, throughput_rps=20000),
    ComponentKind.DATABASE: Baseline(cpu_pct=40, memory_pct=70, disk_pct=55, network_mbps=200, latency_ms=4, throughput_rps=800, disk_growth_pct_per_day=0.5),
    ComponentKind.STORAGE: Baseline(cpu_pct=20, memory_pct=40, disk_pct=60, network_mbps=800, latency_ms=2, throughput_rps=5000, disk_growth_pct_per_day=0.3),
    ComponentKind.APPLICATION: Baseline(cpu_pct=30, memory_pct=50, disk_pct=20, network_mbps=60, latency_ms=25, throughput_rps=300),
    ComponentKind.BUSINESS_SERVICE: Baseline(cpu_pct=0, memory_pct=0, disk_pct=0, network_mbps=0, latency_ms=10, throughput_rps=100),
}


class Component(BaseModel):
    id: str = Field(pattern=r"^[A-Za-z0-9_.\-]+$", max_length=64)
    name: str = ""
    kind: ComponentKind
    baseline: Baseline | None = None
    tags: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _fill_defaults(self) -> "Component":
        if not self.name:
            self.name = self.id
        if self.baseline is None:
            self.baseline = KIND_BASELINES[self.kind].model_copy()
        if self.baseline.capacity_rps is None and self.kind in CAPACITY_HEADROOM:
            self.baseline = self.baseline.model_copy(
                update={"capacity_rps": self.baseline.throughput_rps * CAPACITY_HEADROOM[self.kind]})
        return self


class Dependency(BaseModel):
    """`source` depends on `target`.

    Hard dependencies sharing a non-empty ``group`` are redundant peers: the
    source only fails when every member of the group has failed.
    """

    source: str
    target: str
    kind: DependencyKind = DependencyKind.HARD
    group: str = ""

    @model_validator(mode="after")
    def _no_self(self) -> "Dependency":
        if self.source == self.target:
            raise ValueError("a component cannot depend on itself")
        return self


class TopologyDefinition(BaseModel):
    components: list[Component]
    dependencies: list[Dependency] = Field(default_factory=list)

    @field_validator("components")
    @classmethod
    def _unique_ids(cls, v: list[Component]) -> list[Component]:
        ids = [c.id for c in v]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate component ids: {sorted(dupes)}")
        return v


class DemandSurge(BaseModel):
    """Temporary traffic multiplier (flash crowd, batch window, marketing event)."""

    start_s: float = Field(ge=0)
    end_s: float = Field(gt=0)
    multiplier: float = Field(gt=0, le=20)
    ramp_s: float = Field(0, ge=0)

    @model_validator(mode="after")
    def _order(self) -> "DemandSurge":
        if self.end_s <= self.start_s:
            raise ValueError("surge end_s must be after start_s")
        return self

    def factor(self, t: float) -> float:
        if t < self.start_s or t >= self.end_s:
            return 1.0
        r = 1.0 if self.ramp_s == 0 else min(1.0, (t - self.start_s) / self.ramp_s)
        return 1.0 + (self.multiplier - 1.0) * r


class RetryPolicy(BaseModel):
    """Client retry behaviour towards failing hard dependencies.

    max_retries=0 disables retry amplification. `disable_at_s` models a mitigation
    (circuit breaker / backoff rollout) that switches retries off at that time.
    """

    max_retries: int = Field(0, ge=0, le=10)
    disable_at_s: float | None = Field(None, ge=0)

    def retries_at(self, t: float) -> int:
        return 0 if self.disable_at_s is not None and t >= self.disable_at_s else self.max_retries


class CapacityPolicy(BaseModel):
    """Overload behaviour: sustained utilisation above `crash_ratio` crashes a component."""

    crash_ratio: float | None = Field(1.6, gt=1)
    crash_ticks: int = Field(2, ge=1)
    restart_s: float = Field(300, gt=0)
