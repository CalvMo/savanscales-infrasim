"""Scenario definition: a self-contained, serialisable, replayable experiment."""
from __future__ import annotations

from pydantic import BaseModel, Field, model_validator

from ..domain.models import TopologyDefinition
from ..faults.models import FaultSpec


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

    @model_validator(mode="after")
    def _check(self) -> "ScenarioDefinition":
        ids = {c.id for c in self.topology.components}
        fids = [f.id for f in self.faults]
        if len(set(fids)) != len(fids):
            raise ValueError("duplicate fault ids")
        for f in self.faults:
            if f.target not in ids:
                raise ValueError(f"fault {f.id} targets unknown component {f.target}")
        return self
