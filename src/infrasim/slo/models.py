"""Service level objectives: per-service reliability targets measured against simulated telemetry."""
from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field, model_validator


class SLIKind(StrEnum):
    AVAILABILITY = "availability"  # good = 1 - impairment (same basis as the service-impact availability)
    LATENCY = "latency"            # a tick is good when response_ms <= threshold_ms
    ERRORS = "errors"              # good = 1 - error_pct/100


class SLO(BaseModel):
    """`objective_pct` of time (weighted by tick goodness) must be good over `window_s`.

    The error budget is (100 - objective)% of the window. window_s=None measures the whole run.
    """

    id: str = Field(pattern=r"^[A-Za-z0-9_.\-]+$", max_length=64)
    service: str = Field(description="Business service id")
    sli: SLIKind = SLIKind.AVAILABILITY
    objective_pct: float = Field(99.0, gt=0, lt=100)
    threshold_ms: float | None = Field(None, gt=0, description="latency SLI only")
    window_s: float | None = Field(None, gt=0, description="Rolling window; None = whole run")
    burn_window_s: float = Field(900, gt=0, description="Look-back for the burn rate")
    burn_alert: float = Field(6.0, gt=0, description="Alert when the burn rate reaches this multiple of the sustainable rate")

    @model_validator(mode="after")
    def _check(self) -> "SLO":
        if self.sli is SLIKind.LATENCY and self.threshold_ms is None:
            raise ValueError("latency SLO needs threshold_ms")
        return self

    def good_fraction(self, sample) -> float:
        """Share of one tick that counts as good; `sample` needs impairment, response_ms, error_pct."""
        match self.sli:
            case SLIKind.AVAILABILITY:
                return max(0.0, 1.0 - sample.impairment)
            case SLIKind.LATENCY:
                return 1.0 if sample.response_ms <= self.threshold_ms else 0.0
            case SLIKind.ERRORS:
                return max(0.0, 1.0 - sample.error_pct / 100.0)
        raise ValueError(self.sli)  # pragma: no cover
