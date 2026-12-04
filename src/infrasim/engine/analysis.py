"""Measurable service impact computed from simulation history."""
from __future__ import annotations

from dataclasses import asdict, dataclass

from ..domain.models import ComponentKind, HealthStatus
from .simulation import SimulationEngine


@dataclass
class ServiceImpact:
    service_id: str
    availability_pct: float        # mean(1 - impairment) over the run
    downtime_s: float
    degraded_s: float
    mean_response_ms: float
    peak_response_ms: float
    baseline_response_ms: float
    mean_error_pct: float
    lost_requests: float           # throughput shortfall vs. first observation, scaled
    root_causes: list[str]

    def as_dict(self) -> dict:
        return asdict(self)


def service_impacts(engine: SimulationEngine) -> list[ServiceImpact]:
    hist, dt = engine.history, engine.tick_s
    out: list[ServiceImpact] = []
    if not hist:
        return out
    for comp in engine.topology.by_kind(ComponentKind.BUSINESS_SERVICE):
        cid = comp.id
        ss = [tk.samples[cid] for tk in hist]
        base = ss[0]
        expected = engine.topology.components[cid].baseline.throughput_rps
        lost = sum(max(0.0, expected * engine.telemetry.demand(tk.ts) - tk.samples[cid].throughput_rps) * dt for tk in hist)
        roots: set[str] = set()
        for tk in hist:
            roots |= tk.root_causes[cid] - {cid}
        out.append(ServiceImpact(
            service_id=cid,
            availability_pct=100.0 * sum(1 - s.impairment for s in ss) / len(ss),
            downtime_s=dt * sum(s.status is HealthStatus.DOWN for s in ss),
            degraded_s=dt * sum(s.status is HealthStatus.DEGRADED for s in ss),
            mean_response_ms=sum(s.response_ms for s in ss) / len(ss),
            peak_response_ms=max(s.response_ms for s in ss),
            baseline_response_ms=base.response_ms,
            mean_error_pct=sum(s.error_pct for s in ss) / len(ss),
            lost_requests=lost,
            root_causes=sorted(roots),
        ))
    return out
