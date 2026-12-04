"""Scenario definition: a self-contained, serialisable, replayable experiment."""
from __future__ import annotations

from pydantic import BaseModel, Field, model_validator

from ..autoscaling.models import AutoscalePolicy
from ..domain.models import CapacityPolicy, ComponentKind, DemandSurge, RetryPolicy, TopologyDefinition
from ..faults.models import FaultGenerator, FaultSpec
from ..mitigations.models import MitigationSpec
from ..slo.models import SLO


class ScenarioDefinition(BaseModel):
    name: str
    description: str = ""
    seed: int = 42
    duration_s: float = Field(7200, gt=0)
    tick_s: float = Field(60, gt=0)
    start_hour: float = Field(8, ge=0, lt=24)
    load_amplitude: float = Field(0.35, ge=0, lt=1)
    topology: TopologyDefinition
    faults: list[FaultSpec] = Field(default_factory=list)
    fault_generators: list[FaultGenerator] = Field(default_factory=list)
    demand_surges: list[DemandSurge] = Field(default_factory=list)
    retry_policy: RetryPolicy = Field(default_factory=RetryPolicy)
    capacity_policy: CapacityPolicy = Field(default_factory=CapacityPolicy)
    mitigations: list[MitigationSpec] = Field(default_factory=list)
    autoscaling: list[AutoscalePolicy] = Field(default_factory=list)
    slos: list[SLO] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> "ScenarioDefinition":
        ids = {c.id for c in self.topology.components}
        fids = [f.id for f in self.faults]
        if len(set(fids)) != len(fids):
            raise ValueError("duplicate fault ids")
        for f in self.faults:
            if f.target not in ids:
                raise ValueError(f"fault {f.id} targets unknown component {f.target}")
        for g in self.fault_generators:
            missing = [t for t in g.targets if t not in ids]
            if missing:
                raise ValueError(f"generator {g.id} targets unknown component {missing[0]}")
        for m in self.mitigations:
            if m.target and m.target not in ids:
                raise ValueError(f"mitigation {m.id} targets unknown component {m.target}")
        for a in self.autoscaling:
            missing = [t for t in a.targets if t not in ids]
            if missing:
                raise ValueError(f"autoscaling policy {a.id} targets unknown component {missing[0]}")
        kinds = {c.id: c.kind for c in self.topology.components}
        for s in self.slos:
            if kinds.get(s.service) is not ComponentKind.BUSINESS_SERVICE:
                raise ValueError(f"SLO {s.id} must target a business service, got '{s.service}'")
        if len({s.id for s in self.slos}) != len(self.slos):
            raise ValueError("duplicate SLO ids")
        if len({a.id for a in self.autoscaling}) != len(self.autoscaling):
            raise ValueError("duplicate autoscaling policy ids")
        if len({m.id for m in self.mitigations}) != len(self.mitigations):
            raise ValueError("duplicate mitigation ids")
        if len({g.id for g in self.fault_generators}) != len(self.fault_generators):
            raise ValueError("duplicate generator ids")
        return self
