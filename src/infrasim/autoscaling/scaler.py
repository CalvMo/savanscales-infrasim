"""Autoscaler: evaluates policies each tick and issues (recorded-free, regenerated) scale mitigations."""
from __future__ import annotations

from dataclasses import dataclass, field

from ..domain.topology import Topology
from ..events.log import EventLog
from ..events.models import EventType, Severity
from ..mitigations.manager import MitigationManager
from ..mitigations.models import AUTO_PREFIX, MitigationSpec, MitigationType
from ..telemetry.generator import Sample
from .models import AutoscalePolicy


@dataclass
class _Track:
    above_since: float | None = None
    below_since: float | None = None
    last_action: float = float("-inf")
    outs: int = 0
    ins: int = 0


@dataclass
class Autoscaler:
    policies: list[AutoscalePolicy]
    topology: Topology
    mitigations: MitigationManager
    log: EventLog
    _tracks: dict[tuple[str, str], _Track] = field(default_factory=dict)
    _n: int = 0

    def targets_of(self, policy: AutoscalePolicy) -> list[str]:
        ids = set(policy.targets) | {c.id for c in self.topology.components.values() if c.kind in policy.kinds}
        return sorted(ids)

    def evaluate(self, t: float, samples: dict[str, Sample]) -> None:
        for policy in self.policies:
            if t < policy.start_after_s:
                continue
            for target in self.targets_of(policy):
                self._evaluate(policy, target, t, getattr(samples[target], policy.metric))

    def _evaluate(self, p: AutoscalePolicy, target: str, t: float, value: float) -> None:
        tr = self._tracks.setdefault((p.id, target), _Track())
        tr.above_since = (tr.above_since if tr.above_since is not None else t) if value > p.scale_out_above else None
        tr.below_since = (tr.below_since if tr.below_since is not None else t) if value < p.scale_in_below else None
        if t - tr.last_action < p.cooldown_s:
            return
        desired = self.mitigations.desired_scale(target)
        if tr.above_since is not None and t - tr.above_since >= p.out_for_s and desired < p.max_scale:
            new = min(p.max_scale, desired + p.step)
            self._act(p, target, t, new, p.provision_s,
                      f"{p.metric} {value:.0f} > {p.scale_out_above:g} for {t - tr.above_since:.0f}s: scaling out")
            tr.outs += 1
            tr.last_action, tr.above_since = t, None
        elif tr.below_since is not None and t - tr.below_since >= p.in_for_s and desired > p.min_scale:
            new = max(p.min_scale, desired - p.step)
            self._act(p, target, t, new, 0.0,
                      f"{p.metric} {value:.0f} < {p.scale_in_below:g} for {t - tr.below_since:.0f}s: scaling in")
            tr.ins += 1
            tr.last_action, tr.below_since = t, None

    def _act(self, p: AutoscalePolicy, target: str, t: float, new_scale: float, delay: float, why: str) -> None:
        self._n += 1
        spec = MitigationSpec(id=f"{AUTO_PREFIX}scale-{p.id}-{target}-{self._n}", type=MitigationType.SCALE_OUT, target=target,
                              value=new_scale, delay_s=delay)
        self.mitigations.apply_now(spec)
        lag = f", effective in {delay:.0f}s" if delay else ""
        self.log.emit(t, Severity.INFO, EventType.AUTOSCALE, target,
                      f"Autoscaler {p.id}: {target} {why} to x{new_scale:g}{lag}", [target])

    def summary(self) -> list[dict]:
        out = []
        for (pid, target), tr in sorted(self._tracks.items()):
            out.append({"policy": pid, "target": target, "scale_outs": tr.outs, "scale_ins": tr.ins,
                        "desired_scale": self.mitigations.desired_scale(target)})
        return out
