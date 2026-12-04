"""Simulation engine: SimPy-driven clock, fault processes and per-tick pipeline.

Pipeline per tick:  fault effects -> impact propagation -> telemetry -> event detection -> sinks.
Faults are SimPy processes, so injections/clearances occur at exact simulated times even
between ticks; their effect is observed at the next tick.
"""
from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

import simpy

from ..domain.capacity import solve
from ..domain.impact import DOWN_THRESHOLD, ImpactResult
from ..domain.models import ComponentKind, HealthStatus
from ..domain.topology import Topology
from ..events.log import EventLog
from ..events.models import Event, EventType, Severity
from ..faults.manager import FaultInstance, FaultManager
from ..faults.generator import expand_generators
from ..faults.models import FaultSpec, FaultType
from ..mitigations.manager import MitigationInstance, MitigationManager
from ..autoscaling.scaler import Autoscaler
from ..mitigations.models import AUTO_PREFIX, MitigationSpec
from ..scenarios.models import ScenarioDefinition
from ..slo.tracker import SLOTracker
from ..telemetry.generator import Sample, TelemetryGenerator

THRESHOLDS = {"cpu_pct": (90.0, "CPU"), "memory_pct": (90.0, "Memory"), "disk_pct": (90.0, "Disk")}


class SimStatus(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"


@dataclass
class Tick:
    ts: float
    samples: dict[str, Sample]
    root_causes: dict[str, frozenset[str]]


class SimulationEngine:
    def __init__(self, scenario: ScenarioDefinition, seed: int | None = None):
        self.scenario = scenario
        self.seed = scenario.seed if seed is None else seed
        self.topology = Topology(scenario.topology)
        self.lock = threading.RLock()
        self.tick_listeners: list[Callable[[Tick], None]] = []
        self.event_listeners: list[Callable[[Event], None]] = []
        self.speed = 60.0  # simulated seconds per wall second (used by the runner)
        self._build()

    # -- lifecycle ---------------------------------------------------------
    def _build(self) -> None:
        sc = self.scenario
        self.env = simpy.Environment()
        self.log = EventLog()
        for fn in self.event_listeners:
            self.log.subscribe(fn)
        self.faults = FaultManager(self.env, self.topology, self.log)
        self.mitigations = MitigationManager(self.env, self.topology, self.log, self.faults)
        self.slo = SLOTracker(sc.slos, sc.tick_s, sc.duration_s, self.log)
        self.autoscaler = Autoscaler(sc.autoscaling, self.topology, self.mitigations, self.log)
        self.telemetry = TelemetryGenerator(self.topology, self.seed, sc.start_hour, sc.load_amplitude, sc.demand_surges)
        self.history: list[Tick] = []
        self.status = SimStatus.IDLE
        self.last_impact: ImpactResult | None = None
        self._prev_status: dict[str, HealthStatus] = {}
        self._breached: set[tuple[str, str]] = set()
        self._prev_fail: dict[str, float] = {}      # warm start for the retry-storm solver
        self._prev_shed: dict[str, float] | None = None
        self._overload_streak: dict[str, int] = {}
        self._auto_faults = 0
        for spec in [*sc.faults, *expand_generators(sc.fault_generators, self.topology, self.seed, sc.duration_s)]:
            self.faults.schedule(spec)
        for m in sc.mitigations:
            self.mitigations.schedule(m)
        self.env.process(self._ticker())
        self.log.emit(0.0, Severity.INFO, EventType.SIM_STARTED, "engine",
                      f"Simulation '{sc.name}' initialised (seed={self.seed})")
        self._do_tick()  # baseline observation at t=0

    def reset(self, seed: int | None = None) -> None:
        with self.lock:
            if seed is not None:
                self.seed = seed
            self._build()

    @property
    def now(self) -> float:
        return float(self.env.now)

    @property
    def duration(self) -> float:
        return self.scenario.duration_s

    @property
    def tick_s(self) -> float:
        return self.scenario.tick_s

    # -- stepping ----------------------------------------------------------
    def step(self, n: int = 1) -> int:
        """Advance up to n ticks (bounded by scenario duration); returns ticks executed."""
        done = 0
        with self.lock:
            for _ in range(max(0, n)):
                if self.now >= self.duration:
                    break
                self._advance_to(min(self.duration, self.now + self.tick_s))
                done += 1
            if self.now >= self.duration and self.status is not SimStatus.COMPLETED:
                self.status = SimStatus.COMPLETED
                self.log.emit(self.now, Severity.INFO, EventType.SIM_COMPLETED, "engine", "Simulation completed")
            elif done and self.status is SimStatus.IDLE:
                self.status = SimStatus.PAUSED
        return done

    def run_to_completion(self) -> None:
        with self.lock:
            while self.now < self.duration:
                self.step(256)

    def _advance_to(self, target: float) -> None:
        # Process every event up to and including `target` (SimPy's until= excludes it).
        while self.env.peek() <= target:
            self.env.step()
        if self.env.now < target:
            self.env.run(until=target)

    def _ticker(self):
        while True:
            yield self.env.timeout(self.tick_s)
            self._do_tick()

    # -- manual interventions ------------------------------------------------
    def inject_fault(self, spec: FaultSpec) -> FaultInstance:
        with self.lock:
            return self.faults.inject_now(spec)

    def apply_mitigation(self, spec: MitigationSpec) -> MitigationInstance:
        with self.lock:
            return self.mitigations.apply_now(spec)

    def recover_fault(self, fault_id: str) -> FaultInstance:
        with self.lock:
            return self.faults.recover(fault_id)

    # -- per-tick pipeline ---------------------------------------------------
    def _do_tick(self) -> None:
        t = self.now
        effects = self.faults.effects(t)
        own = {cid: fx.impairment for cid, fx in effects.items()}
        sc = self.scenario
        mit = self.mitigations
        self.telemetry.admit = mit.admit
        load = solve(self.topology, own, self.telemetry.demand(t) * mit.admit, mit.retries(sc.retry_policy.retries_at(t)),
                     self._prev_fail, self._prev_shed, mit.capacity_scale(t))
        impact = load.impact
        self._prev_fail = dict(impact.effective)
        self._prev_shed = load.shed
        samples = self.telemetry.sample(t, impact, effects, load)
        self.last_impact = impact
        self._check_overload(t, load.utilization, impact)
        tick = Tick(t, samples, impact.root_causes)
        self.history.append(tick)
        self._detect_events(t, samples, impact)
        self.slo.observe(t, samples)
        self.autoscaler.evaluate(t, samples)
        for fn in self.tick_listeners:
            fn(tick)

    def _check_overload(self, t: float, utilization: dict[str, float], impact: ImpactResult) -> None:
        """Sustained overload crashes a component (auto outage + restart), shifting load to its peers."""
        pol = self.scenario.capacity_policy
        if pol.crash_ratio is None:
            return
        for cid, u in utilization.items():
            if u > pol.crash_ratio and impact.effective[cid] < DOWN_THRESHOLD:
                n = self._overload_streak.get(cid, 0) + 1
                self._overload_streak[cid] = n
                if n >= pol.crash_ticks:
                    self._overload_streak[cid] = 0
                    self._auto_faults += 1
                    start = t + 1e-3
                    self.faults.schedule(FaultSpec(
                        id=f"{AUTO_PREFIX}overload-{cid}-{self._auto_faults}", type=FaultType.OUTAGE, target=cid, start_s=start,
                        end_s=start + pol.restart_s, recovery_s=pol.restart_s))
                    self.log.emit(t, Severity.MAJOR, EventType.THRESHOLD_BREACH, cid,
                                  f"{cid} crashed under overload ({u:.0%} of capacity); restarting", [cid])
            else:
                self._overload_streak[cid] = 0

    def _detect_events(self, t: float, samples: dict[str, Sample], impact: ImpactResult) -> None:
        for cid in self.topology.eval_order:
            s = samples[cid]
            kind = self.topology.components[cid].kind
            prev = self._prev_status.get(cid, HealthStatus.HEALTHY)
            if s.status is not prev:
                self._state_event(t, cid, kind, prev, s.status, impact)
                self._prev_status[cid] = s.status
            if kind is ComponentKind.BUSINESS_SERVICE:
                continue
            sat_key = (cid, "saturation")
            if s.utilization_pct >= 100 and sat_key not in self._breached:
                self._breached.add(sat_key)
                self.log.emit(t, Severity.WARNING, EventType.THRESHOLD_BREACH, cid,
                              f"{cid} saturated: offered load {s.utilization_pct:.0f}% of capacity"
                              + (f" (retry amplification x{s.retry_factor:.1f})" if s.retry_factor > 1.2 else ""), [cid])
            elif s.utilization_pct < 90 and sat_key in self._breached:
                self._breached.discard(sat_key)
                self.log.emit(t, Severity.INFO, EventType.THRESHOLD_CLEARED, cid,
                              f"{cid} no longer saturated ({s.utilization_pct:.0f}% of capacity)", [cid])
            for metric, (limit, label) in THRESHOLDS.items():
                value = getattr(s, metric)
                key = (cid, metric)
                if value >= limit and key not in self._breached:
                    self._breached.add(key)
                    self.log.emit(t, Severity.WARNING, EventType.THRESHOLD_BREACH, cid,
                                  f"{label} on {cid} at {value:.0f}% (threshold {limit:.0f}%)", [cid])
                elif value < limit - 5 and key in self._breached:
                    self._breached.discard(key)
                    self.log.emit(t, Severity.INFO, EventType.THRESHOLD_CLEARED, cid,
                                  f"{label} on {cid} back to {value:.0f}%", [cid])

    def _state_event(self, t, cid, kind, prev, new, impact) -> None:
        causes = sorted(impact.root_causes[cid] - {cid})
        via = f" (caused by {', '.join(causes)})" if causes else ""
        is_service = kind is ComponentKind.BUSINESS_SERVICE
        if new is HealthStatus.HEALTHY:
            etype = EventType.SERVICE_RESTORED if is_service else EventType.STATE_CHANGE
            sev, msg = Severity.INFO, f"{cid} recovered to healthy"
        elif new is HealthStatus.DOWN:
            etype = EventType.SERVICE_IMPACT if is_service else EventType.STATE_CHANGE
            sev = Severity.CRITICAL if is_service else Severity.MAJOR
            msg = f"{cid} is DOWN{via}"
        else:
            etype = EventType.SERVICE_IMPACT if is_service else EventType.STATE_CHANGE
            sev = Severity.MINOR if is_service else Severity.WARNING
            msg = f"{cid} is {'recovering' if prev is HealthStatus.DOWN else 'degraded'}{via}"
        self.log.emit(t, sev, etype, cid, msg, sorted({cid, *causes}))

    # -- read access -----------------------------------------------------------
    def latest(self) -> Tick:
        return self.history[-1]

    def series(self, component_id: str, metric: str) -> tuple[list[float], list[float]]:
        self.topology.require(component_id)
        xs = [tk.ts for tk in self.history]
        ys = [getattr(tk.samples[component_id], metric) for tk in self.history]
        return xs, ys
