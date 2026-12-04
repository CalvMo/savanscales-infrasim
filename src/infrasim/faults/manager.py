"""Fault lifecycle management on top of SimPy processes."""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

import simpy

from ..domain.topology import Topology
from ..events.log import EventLog
from ..events.models import EventType, Severity
from .models import FaultEffect, FaultSpec, FaultType, effect_at


class FaultState(StrEnum):
    SCHEDULED = "scheduled"
    ACTIVE = "active"
    RECOVERING = "recovering"
    RESOLVED = "resolved"


@dataclass
class FaultInstance:
    spec: FaultSpec
    state: FaultState = FaultState.SCHEDULED
    started_at: float | None = None
    cleared_at: float | None = None
    resolved_at: float | None = None


class FaultManager:
    def __init__(self, env: simpy.Environment, topology: Topology, log: EventLog):
        self.env = env
        self.topology = topology
        self.log = log
        self.instances: dict[str, FaultInstance] = {}

    # -- public API --------------------------------------------------------
    def schedule(self, spec: FaultSpec) -> FaultInstance:
        """Register a fault; it begins at spec.start_s (or now if that has passed)."""
        self.topology.require(spec.target)
        if spec.id in self.instances:
            raise ValueError(f"fault '{spec.id}' already exists")
        inst = FaultInstance(spec)
        self.instances[spec.id] = inst
        self.env.process(self._lifecycle(inst))
        return inst

    def inject_now(self, spec: FaultSpec) -> FaultInstance:
        # Start just after the current instant so a replay (which schedules from t=0)
        # orders the fault after the tick that already happened at `now`.
        start = float(self.env.now) + 1e-3
        spec = spec.model_copy(update={"start_s": start, "end_s": None if spec.end_s is None else max(spec.end_s, start + 1)})
        return self.schedule(spec)

    def recover(self, fault_id: str) -> FaultInstance:
        inst = self.instances.get(fault_id)
        if inst is None:
            raise KeyError(fault_id)
        if inst.state is FaultState.ACTIVE:
            # Recorded as an explicit end time (just after "now") so replays are exact.
            end = float(self.env.now) + 1e-3
            if inst.spec.end_s is None or inst.spec.end_s > end:
                inst.spec = inst.spec.model_copy(update={"end_s": end})
                self.env.process(self._delayed_clear(inst, 1e-3))
        return inst

    def _delayed_clear(self, inst: FaultInstance, delay: float):
        yield self.env.timeout(delay)
        if inst.state is FaultState.ACTIVE:
            self._clear(inst)

    def effects(self, now: float) -> dict[str, FaultEffect]:
        out: dict[str, FaultEffect] = {}
        for inst in self.instances.values():
            eff = self._effect(inst, now)
            if eff is not None:
                out.setdefault(inst.spec.target, FaultEffect()).merge(eff)
        return out

    def live(self) -> list[FaultInstance]:
        """Faults that are scheduled, active or recovering (i.e. not yet resolved)."""
        return [i for i in self.instances.values() if i.state is not FaultState.RESOLVED]

    def active(self) -> list[FaultInstance]:
        return [i for i in self.instances.values() if i.state in (FaultState.ACTIVE, FaultState.RECOVERING)]

    # -- internals ---------------------------------------------------------
    def _effect(self, inst: FaultInstance, now: float) -> FaultEffect | None:
        spec = inst.spec
        if inst.state is FaultState.ACTIVE:
            return effect_at(spec, now - inst.started_at)
        if inst.state is FaultState.RECOVERING:
            p = 1.0 if spec.recovery_s == 0 else min(1.0, (now - inst.cleared_at) / spec.recovery_s)
            peak = effect_at(spec, inst.cleared_at - inst.started_at)
            remaining = 1.0 - p
            # restart clears resource floors/latency; impairment decays, cold-start load remains
            return FaultEffect(impairment=peak.impairment * remaining, warmup=remaining)
        return None

    def _lifecycle(self, inst: FaultInstance):
        spec = inst.spec
        if spec.start_s > self.env.now:
            yield self.env.timeout(spec.start_s - self.env.now)
        inst.state = FaultState.ACTIVE
        inst.started_at = self.env.now
        self.log.emit(self.env.now, Severity.MAJOR if spec.type is not FaultType.OUTAGE else Severity.CRITICAL,
                      EventType.FAULT_INJECTED, spec.target,
                      f"Fault {spec.id} ({spec.type.value}) began on {spec.target}",
                      [spec.target], spec.id)
        if spec.end_s is not None:
            yield self.env.timeout(max(0.0, spec.end_s - self.env.now))
            if inst.state is FaultState.ACTIVE:
                self._clear(inst)

    def _clear(self, inst: FaultInstance) -> None:
        spec = inst.spec
        inst.state = FaultState.RECOVERING
        inst.cleared_at = self.env.now
        self.log.emit(self.env.now, Severity.INFO, EventType.FAULT_CLEARED, spec.target,
                      f"Fault {spec.id} cleared on {spec.target}; recovery in progress", [spec.target], spec.id)
        self.env.process(self._finish_recovery(inst))

    def _finish_recovery(self, inst: FaultInstance):
        if inst.spec.recovery_s:
            yield self.env.timeout(inst.spec.recovery_s)
        else:
            yield self.env.timeout(0)
        inst.state = FaultState.RESOLVED
        inst.resolved_at = self.env.now
        self.log.emit(self.env.now, Severity.INFO, EventType.RECOVERY_COMPLETED, inst.spec.target,
                      f"{inst.spec.target} fully recovered from {inst.spec.id}", [inst.spec.target], inst.spec.id)
