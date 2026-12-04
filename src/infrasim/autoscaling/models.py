"""Autoscaling policy: rules that add or remove capacity based on observed metrics."""
from __future__ import annotations

from pydantic import BaseModel, Field, model_validator

from ..domain.models import ComponentKind

SCALING_METRICS = ("utilization_pct", "cpu_pct", "response_ms", "error_pct", "memory_pct")


class AutoscalePolicy(BaseModel):
    """Threshold rule with hysteresis, cooldown and provisioning lag.

    Scale-out fires when `metric` stays above `scale_out_above` for `out_for_s`; scale-in when it stays below
    `scale_in_below` for `in_for_s`. Each action moves the capacity factor by `step` (replicas), within
    [min_scale, max_scale]. Scale-out takes `provision_s` to become effective; scale-in is immediate.
    """

    id: str = Field(pattern=r"^[A-Za-z0-9_.\-]+$")
    targets: list[str] = Field(default_factory=list)
    kinds: list[ComponentKind] = Field(default_factory=list)
    metric: str = "utilization_pct"
    scale_out_above: float = Field(80, gt=0)
    scale_in_below: float = Field(30, ge=0)
    out_for_s: float = Field(120, ge=0)
    in_for_s: float = Field(900, ge=0)
    step: float = Field(1.0, gt=0)
    min_scale: float = Field(1.0, gt=0)
    max_scale: float = Field(4.0, gt=0)
    provision_s: float = Field(180, ge=0)
    cooldown_s: float = Field(300, ge=0)
    start_after_s: float = Field(0, ge=0)

    @model_validator(mode="after")
    def _check(self) -> "AutoscalePolicy":
        if not self.targets and not self.kinds:
            raise ValueError("autoscale policy needs targets or kinds")
        if ComponentKind.BUSINESS_SERVICE in self.kinds:
            raise ValueError("business services have no capacity to scale")
        if self.metric not in SCALING_METRICS:
            raise ValueError(f"metric must be one of {', '.join(SCALING_METRICS)}")
        if self.scale_in_below >= self.scale_out_above:
            raise ValueError("scale_in_below must be lower than scale_out_above (hysteresis)")
        if self.min_scale > self.max_scale:
            raise ValueError("min_scale must not exceed max_scale")
        return self
