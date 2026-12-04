"""Multi-run comparison: service impact deltas and metric overlays across saved runs."""
from __future__ import annotations

from dataclasses import dataclass, field

from .persistence.db import Repository, RunRow
from .telemetry.generator import Sample

MIN_RUNS, MAX_RUNS = 2, 6


class ComparisonError(ValueError):
    pass


@dataclass
class ServiceDelta:
    service_id: str
    run_id: int
    availability_pct: float
    downtime_s: float
    degraded_s: float
    peak_response_ms: float
    lost_requests: float
    d_availability_pts: float  # vs the first (reference) run
    d_downtime_s: float
    d_lost_requests: float


@dataclass
class RunComparison:
    runs: list[RunRow]
    services: list[ServiceDelta] = field(default_factory=list)

    def label(self, run: RunRow) -> str:
        return f"#{run.id} {run.scenario_name} (seed {run.seed})"

    @property
    def reference(self) -> RunRow:
        return self.runs[0]

    def service_ids(self) -> list[str]:
        seen: dict[str, None] = {}
        for d in self.services:
            seen.setdefault(d.service_id)
        return list(seen)

    def component_ids(self) -> list[str]:
        """Components present in every compared run."""
        sets = [{c["id"] for c in r.definition["topology"]["components"]} for r in self.runs]
        return sorted(set.intersection(*sets))

    def as_dict(self) -> dict:
        return {"reference": self.reference.id,
                "runs": [{"id": r.id, "label": self.label(r), "scenario": r.scenario_name, "seed": r.seed,
                          "sim_time_s": r.sim_time} for r in self.runs],
                "services": [d.__dict__ for d in self.services]}


def compare_runs(repo: Repository, run_ids: list[int]) -> RunComparison:
    ids = list(dict.fromkeys(run_ids))  # de-duplicate, keep order; first = reference
    if not MIN_RUNS <= len(ids) <= MAX_RUNS:
        raise ComparisonError(f"select between {MIN_RUNS} and {MAX_RUNS} distinct runs")
    runs = []
    for rid in ids:
        r = repo.get_run(rid)
        if r is None:
            raise ComparisonError(f"run {rid} not found")
        runs.append(r)
    ref = {s["service_id"]: s for s in runs[0].summary}
    cmp = RunComparison(runs)
    for r in runs:
        for s in r.summary:
            base = ref.get(s["service_id"])
            cmp.services.append(ServiceDelta(
                service_id=s["service_id"], run_id=r.id, availability_pct=s["availability_pct"],
                downtime_s=s["downtime_s"], degraded_s=s["degraded_s"], peak_response_ms=s["peak_response_ms"],
                lost_requests=s["lost_requests"],
                d_availability_pts=s["availability_pct"] - base["availability_pct"] if base else 0.0,
                d_downtime_s=s["downtime_s"] - base["downtime_s"] if base else 0.0,
                d_lost_requests=s["lost_requests"] - base["lost_requests"] if base else 0.0))
    return cmp


def metric_overlay(repo: Repository, cmp: RunComparison, component_id: str, metric: str) -> dict[int, tuple[list[float], list[float]]]:
    """Per-run (ts, value) series for one component metric."""
    if metric not in Sample.METRICS:
        raise ComparisonError(f"unknown metric '{metric}'")
    if component_id not in cmp.component_ids():
        raise ComparisonError(f"component '{component_id}' is not present in every selected run")
    out = {}
    for r in cmp.runs:
        rows = repo.run_metrics(r.id, component_id)
        out[r.id] = ([m.ts for m in rows], [getattr(m, metric) for m in rows])
    return out
