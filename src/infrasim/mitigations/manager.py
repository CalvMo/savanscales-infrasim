"""Applies mitigations at exact simulated times (SimPy processes) and exposes the resulting state."""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

import simpy

from ..domain.topology import Topology
from ..events.log import EventLog
from ..events.models import EventType, Severity
from ..faults.manager import FaultManager, FaultState
from ..faults.models import FaultSpec, FaultType
from .models import AUTO_PREFIX, MitigationSpec, MitigationType

RESTART_DOWNTIME_S = 60.0
RESTART_WARMUP_S = 120.0
AUTO_RESTART_PREFIX = AUTO_PREFIX + "restart-"


class MitigationState(StrEnum):
    SCHEDULED = "scheduled"
    APPLIED = "applied"


@dataclass
class MitigationInstance:
    spec: MitigationSpec
    state: MitigationState = MitigationState.SCHEDULED
    applied_at: float | None = None


class MitigationManager:
    def __init__(self, env: simpy.Environment, topology: Topology, log: EventLog, faults: FaultManager):
        self.env, self.topology, self.log, self.faults = env, topology, log, faults
        self.instances: dict[str, MitigationInstance] = {}
        self.retries_override: int | None = None
        self.admit: float = 1.0
        self._scale: dict[str, tuple[float, float, float, float]] = {}  # target -> (t0, delay, from, to)
        self._restarts = 0

    # -- scheduling ----------------------------------------------------------
    def schedule(self, spec: MitigationSpec) -> MitigationInstance:
        if spec.target:
            self.topology.require(spec.target)
        if spec.id in self.instances:
            raise ValueError(f"mitigation '{spec.id}' already exists")
        inst = MitigationInstance(spec)
        self.instances[spec.id] = inst
        self.env.process(self._run(inst))
        return inst

    def apply_now(self, spec: MitigationSpec) -> MitigationInstance:
        # Just after "now" so replays (which schedule from t=0) order it after the tick that already ran.
        return self.schedule(spec.model_copy(update={"at_s": float(self.env.now) + 1e-3}))

    def _run(self, inst: MitigationInstance):
        if inst.spec.at_s > self.env.now:
            yield self.env.timeout(inst.spec.at_s - self.env.now)
        self._apply(inst)

    def _apply(self, inst: MitigationInstance) -> None:
        spec, now = inst.spec, float(self.env.now)
        match spec.type:
            case MitigationType.SET_RETRIES:
                self.retries_override = int(spec.value)
            case MitigationType.SHED_LOAD:
                self.admit = float(spec.value)
            case MitigationType.SCALE_OUT:
                self._scale[spec.target] = (now, spec.delay_s, self._scale_now(spec.target, now), float(spec.value))
            case MitigationType.RESTART:
                self._restart(spec.target, spec.delay_s or RESTART_DOWNTIME_S, now)
        inst.state, inst.applied_at = MitigationState.APPLIED, now
        if not spec.id.startswith(AUTO_PREFIX):  # the autoscaler logs its own, more informative event
            self.log.emit(now, Severity.INFO, EventType.MITIGATION_APPLIED, spec.target or "operator",
                          f"Mitigation {spec.id}: {spec.describe()}", [spec.target] if spec.target else [])

    def _restart(self, target: str, downtime: float, now: float) -> None:
        for inst in list(self.faults.instances.values()):
            if inst.spec.target == target and inst.state is FaultState.ACTIVE:
                self.faults.recover(inst.spec.id)
        self._restarts += 1
        start = now + 1e-3
        self.faults.schedule(FaultSpec(id=f"{AUTO_RESTART_PREFIX}{target}-{self._restarts}", type=FaultType.OUTAGE, target=target,
                                       start_s=start, end_s=start + downtime, recovery_s=RESTART_WARMUP_S))

    # -- state read by the engine ----------------------------------------------
    def retries(self, policy_retries: int) -> int:
        return policy_retries if self.retries_override is None else self.retries_override

    def _scale_now(self, target: str, t: float) -> float:
        if target not in self._scale:
            return 1.0
        t0, delay, frm, to = self._scale[target]
        r = 1.0 if delay == 0 else min(1.0, max(0.0, (t - t0) / delay))
        return frm + (to - frm) * r

    def desired_scale(self, target: str) -> float:
        """Capacity factor the target is heading towards (equals the current one when no ramp is pending)."""
        return self._scale[target][3] if target in self._scale else 1.0

    def capacity_scale(self, t: float) -> dict[str, float]:
        return {c: self._scale_now(c, t) for c in self._scale}
