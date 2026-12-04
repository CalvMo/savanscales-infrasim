"""Impact propagation: from per-component own impairment to effective service health.

Impairment is a float in [0, 1]: 0 = fully healthy, 1 = down.

Rules (evaluated dependencies-first):
  * hard dependency group impairment = min over members (redundancy), plus a
    small failover penalty proportional to the fraction of members down;
  * effective = max(own, worst hard group, SOFT_WEIGHT * worst soft dependency);
  * survivors of a partially failed redundant group absorb the failed peers'
    load (load multiplier n / (n - k)).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .models import HealthStatus
from .topology import Topology

DOWN_THRESHOLD = 0.99
DEGRADED_THRESHOLD = 0.05
SOFT_WEIGHT = 0.4
FAILOVER_PENALTY = 0.25
MAX_LOAD_MULTIPLIER = 4.0


def status_of(impairment: float) -> HealthStatus:
    if impairment >= DOWN_THRESHOLD:
        return HealthStatus.DOWN
    if impairment >= DEGRADED_THRESHOLD:
        return HealthStatus.DEGRADED
    return HealthStatus.HEALTHY


@dataclass
class ImpactResult:
    effective: dict[str, float]
    status: dict[str, HealthStatus]
    root_causes: dict[str, frozenset[str]]
    load_multiplier: dict[str, float]
    own: dict[str, float] = field(default_factory=dict)

    def affected(self) -> list[str]:
        return [c for c, s in self.status.items() if s is not HealthStatus.HEALTHY]


def propagate(topology: Topology, own: dict[str, float]) -> ImpactResult:
    effective: dict[str, float] = {}
    roots: dict[str, frozenset[str]] = {}
    for cid in topology.eval_order:
        o = min(1.0, max(0.0, own.get(cid, 0.0)))
        eff = o
        causes: set[str] = {cid} if o >= DEGRADED_THRESHOLD else set()
        for group in topology.hard_groups(cid):
            vals = [effective[m] for m in group.members]
            worst_alive = min(vals)
            down_frac = sum(v >= DOWN_THRESHOLD for v in vals) / len(vals)
            g = worst_alive if worst_alive >= DOWN_THRESHOLD else max(worst_alive, FAILOVER_PENALTY * down_frac)
            if g > 0:
                eff = max(eff, g)
                # root causes: members contributing impairment
                for m in group.members:
                    if effective[m] >= DEGRADED_THRESHOLD:
                        causes |= roots[m]
        for tgt in topology.soft_dependencies(cid):
            s = SOFT_WEIGHT * effective[tgt]
            if s > 0:
                eff = max(eff, s)
                if effective[tgt] >= DEGRADED_THRESHOLD:
                    causes |= roots[tgt]
        effective[cid] = eff
        roots[cid] = frozenset(causes)

    load = {cid: 1.0 for cid in topology.components}
    for cid in topology.components:
        for group in topology.hard_groups(cid):
            n = len(group.members)
            if n < 2:
                continue
            down = [m for m in group.members if effective[m] >= DOWN_THRESHOLD]
            if 0 < len(down) < n:
                boost = min(MAX_LOAD_MULTIPLIER, n / (n - len(down)))
                for m in group.members:
                    if m not in down:
                        load[m] = max(load[m], boost)
    status = {c: status_of(v) for c, v in effective.items()}
    return ImpactResult(effective, status, roots, load, dict(own))


def simulate_failure(topology: Topology, component_id: str) -> ImpactResult:
    """What-if: total outage of one component, everything else healthy."""
    topology.require(component_id)
    return propagate(topology, {component_id: 1.0})
