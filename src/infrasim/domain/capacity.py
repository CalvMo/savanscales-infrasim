"""Capacity-driven saturation and retry-storm amplification.

For every component:   offered = demand x load_multiplier x baseline_throughput x A
where A is the retry amplification caused by callers retrying failed requests:
        A(p, k) = sum_{i=0..k} p^i = (1 - p^(k+1)) / (1 - p)      (p = failure probability)

Utilisation u = offered / capacity. Above 1 the component sheds load, and overload also
wastes capacity (congestion collapse: usable capacity falls by up to 50 %):
        shed = 1 - cap_eff / offered,  cap_eff = capacity x (1 - 0.5 x min(1, u - 1))
Shedding raises p, which raises A, which raises offered load: a feedback loop with two
stable states (healthy / storm) when baseline utilisation is high enough. The solver
warm-starts from the previous tick's failure estimate, so a storm triggered by a transient
fault persists after the trigger is gone (metastable failure) until retries are disabled.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .impact import DOWN_THRESHOLD, ImpactResult, propagate
from .models import DependencyKind
from .topology import Topology

MAX_SHED = 0.9
COLLAPSE = 0.5
ITERATIONS = 16
DAMPING = 0.5


@dataclass
class LoadSolution:
    impact: ImpactResult
    offered_rps: dict[str, float]
    utilization: dict[str, float]     # offered / capacity (0 when no capacity limit)
    retry_factor: dict[str, float]    # A, >= 1
    shed: dict[str, float] | None = None  # saturation-induced impairment (warm start for the next tick)
    capacity_scale: dict[str, float] = field(default_factory=dict)

    @classmethod
    def neutral(cls, impact: ImpactResult) -> "LoadSolution":
        z = {c: 0.0 for c in impact.effective}
        return cls(impact, dict(z), dict(z), {c: 1.0 for c in z})


def attempts_factor(p: float, retries: int) -> float:
    if retries <= 0 or p <= 0:
        return 1.0
    p = min(p, 0.999)
    return (1.0 - p ** (retries + 1)) / (1.0 - p)


def shed_fraction(utilization: float) -> float:
    if utilization <= 1.0:
        return 0.0
    cap_eff = 1.0 - COLLAPSE * min(1.0, utilization - 1.0)
    return min(MAX_SHED, 1.0 - cap_eff / utilization)


def solve(topology: Topology, fault_own: dict[str, float], demand: float, retries: int,
          prev_failure: dict[str, float] | None = None, prev_shed: dict[str, float] | None = None,
          capacity_scale: dict[str, float] | None = None) -> LoadSolution:
    comps = topology.components
    fail = {c: (prev_failure or {}).get(c, 0.0) for c in comps}
    sat = {c: (prev_shed or {}).get(c, 0.0) for c in comps}
    callers: dict[str, list[str]] = {
        c: [a for a, _, d in topology.graph.in_edges(c, data="dep") if d.kind is DependencyKind.HARD] for c in comps}
    impact = propagate(topology, fault_own)
    offered, util, amp = {}, {}, {}
    for _ in range(ITERATIONS):
        own = {c: max(fault_own.get(c, 0.0), sat[c]) for c in comps}
        impact = propagate(topology, own)
        delta = 0.0
        for c, comp in comps.items():
            b = comp.baseline
            live_callers = [a for a in callers[c] if impact.effective[a] < DOWN_THRESHOLD]
            amp[c] = attempts_factor(fail[c], retries) if live_callers else 1.0
            host_dead = fault_own.get(c, 0.0) >= DOWN_THRESHOLD
            offered[c] = 0.0 if host_dead else demand * impact.load_multiplier[c] * b.throughput_rps * amp[c]
            cap = b.capacity_rps * (capacity_scale or {}).get(c, 1.0) if b.capacity_rps else 0.0
            util[c] = offered[c] / cap if cap else 0.0
            target = shed_fraction(util[c])
            new_sat = DAMPING * sat[c] + (1 - DAMPING) * target
            new_fail = DAMPING * fail[c] + (1 - DAMPING) * impact.effective[c]
            delta = max(delta, abs(new_sat - sat[c]), abs(new_fail - fail[c]))
            sat[c], fail[c] = new_sat, new_fail
        if delta < 1e-3:
            break
    sat = {c: (v if v >= 0.005 else 0.0) for c, v in sat.items()}  # snap away damping residue
    own = {c: max(fault_own.get(c, 0.0), sat[c]) for c in comps}
    impact = propagate(topology, own)
    return LoadSolution(impact, offered, util, amp, dict(sat), dict(capacity_scale or {}))
