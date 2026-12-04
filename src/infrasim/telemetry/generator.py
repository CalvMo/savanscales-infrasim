"""Deterministic telemetry generation.

Each component owns an independent RNG stream derived from (master seed, component id),
and consumes a fixed number of draws per tick, so output depends only on the seed,
topology and fault timeline -- never on wall-clock time or iteration quirks.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass

import numpy as np

from ..domain.capacity import LoadSolution
from ..domain.impact import DOWN_THRESHOLD, ImpactResult
from ..domain.models import DemandSurge, HealthStatus
from ..domain.topology import Topology
from ..faults.models import FaultEffect

TIMEOUT_MS = 30_000.0
DAY_S = 86_400.0


@dataclass(frozen=True)
class Sample:
    ts: float
    component_id: str
    cpu_pct: float
    memory_pct: float
    disk_pct: float
    network_mbps: float
    latency_ms: float
    throughput_rps: float
    response_ms: float
    error_pct: float
    impairment: float
    status: HealthStatus
    utilization_pct: float = 0.0   # offered load / capacity (can exceed 100)
    retry_factor: float = 1.0      # request amplification from client retries
    capacity_scale: float = 1.0    # replicas / capacity factor applied by scaling mitigations

    METRICS = ("cpu_pct", "memory_pct", "disk_pct", "network_mbps", "latency_ms",
               "throughput_rps", "response_ms", "error_pct", "impairment", "utilization_pct", "retry_factor", "capacity_scale")


def _stream(seed: int, cid: str) -> np.random.Generator:
    h = int.from_bytes(hashlib.sha256(cid.encode()).digest()[:8], "big")
    return np.random.default_rng(np.random.SeedSequence([seed, h]))


class TelemetryGenerator:
    def __init__(self, topology: Topology, seed: int, start_hour: float = 8.0, load_amplitude: float = 0.35,
                 surges: list[DemandSurge] | None = None):
        self.topology = topology
        self.seed = seed
        self.start_s = start_hour * 3600.0
        self.amp = load_amplitude
        self.surges = surges or []
        self.admit = 1.0  # fraction of traffic admitted at the edge (load-shedding mitigation)
        self._rng = {cid: _stream(seed, cid) for cid in topology.components}
        self._ar = {cid: np.zeros(3) for cid in topology.components}  # smoothed cpu/mem/lat noise

    def demand(self, t: float) -> float:
        """Diurnal demand factor (peaks mid-afternoon) times any active demand surges."""
        tod = (self.start_s + t) % DAY_S
        d = 1.0 + self.amp * math.sin(2 * math.pi * (tod / DAY_S - 0.33))
        for surge in self.surges:
            d *= surge.factor(t)
        return d

    def sample(self, t: float, impact: ImpactResult, effects: dict[str, FaultEffect],
               load_state: LoadSolution | None = None) -> dict[str, Sample]:
        ls = load_state or LoadSolution.neutral(impact)
        demand = self.demand(t) * self.admit
        out: dict[str, Sample] = {}
        response: dict[str, float] = {}
        for cid in self.topology.eval_order:  # dependencies first, for response-time roll-up
            comp = self.topology.components[cid]
            b = comp.baseline
            fx = effects.get(cid) or FaultEffect()
            eff = impact.effective[cid]
            host_dead = impact.own.get(cid, 0.0) >= DOWN_THRESHOLD
            is_down = eff >= DOWN_THRESHOLD

            eps = self._rng[cid].standard_normal(4)
            ar = self._ar[cid]
            ar[:] = 0.7 * ar + 0.3 * eps[:3]
            load = demand * impact.load_multiplier[cid]

            amp, util = ls.retry_factor[cid], ls.utilization[cid]
            cpu = b.cpu_pct * load * amp * (1 + 0.08 * ar[0] * 3)
            cpu = max(cpu * (1 - 0.5 * eff), fx.cpu_floor) + 25 * fx.warmup * (1 if b.cpu_pct else 0)
            if util > 1:  # saturated: CPU pinned near 100% whatever is being shed
                cpu = max(cpu, 95 + 4 * min(1.0, util - 1))
            mem = b.memory_pct * (0.92 + 0.08 * load) + 1.2 * ar[1]
            mem = max(mem, fx.memory_floor)
            disk = b.disk_pct + b.disk_growth_pct_per_day * (self.start_s + t) / DAY_S + 0.05 * eps[3]
            disk = max(disk, fx.disk_floor)

            rho = min(0.95, max(0.0, cpu / 100.0))
            if util > 0.8:
                rho = max(rho, min(0.97, util))
            rho0 = min(0.95, b.cpu_pct / 100.0)
            queue = (1 - rho0) / (1 - rho)
            latency = b.latency_ms * queue * math.exp(0.1 * ar[2]) + fx.extra_latency_ms

            avail = (1 - eff) * (1 - fx.loss)
            net = b.network_mbps * load * avail
            tput = b.throughput_rps * load * avail
            err = 100.0 * min(1.0, eff + fx.loss * (1 - eff))

            if host_dead:
                cpu = mem = net = tput = 0.0
            elif is_down:
                cpu *= 0.3
                tput = net = 0.0
            if is_down:
                err = 100.0

            # response time: own latency + slowest hard-dependency group (best member of each)
            dep_resp = 0.0
            for g in self.topology.hard_groups(cid):
                dep_resp = max(dep_resp, min(response[m] for m in g.members))
            if is_down:
                resp = TIMEOUT_MS
            else:
                own_imp = impact.own.get(cid, 0.0)
                resp = min(TIMEOUT_MS, (latency + dep_resp) * (1 + 2 * own_imp))
            response[cid] = resp

            out[cid] = Sample(
                ts=t, component_id=cid,
                cpu_pct=_clip(cpu, 0, 100), memory_pct=_clip(mem, 0, 100), disk_pct=_clip(disk, 0, 100),
                network_mbps=max(0.0, net), latency_ms=min(TIMEOUT_MS, max(0.0, latency)),
                throughput_rps=max(0.0, tput), response_ms=resp, error_pct=_clip(err, 0, 100),
                impairment=eff, status=impact.status[cid],
                utilization_pct=100.0 * util, retry_factor=amp,
                capacity_scale=ls.capacity_scale.get(cid, 1.0),
            )
        return out


def _clip(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else float(v)
