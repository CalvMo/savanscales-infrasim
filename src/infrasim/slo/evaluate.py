"""SLO evaluation of saved runs (recomputed from stored telemetry, so SLOs can be judged after the fact)."""
from __future__ import annotations

from ..persistence.db import Repository, RunRow
from ..scenarios.models import ScenarioDefinition
from .tracker import SLOTracker, evaluate_rows


def evaluate_run(repo: Repository, run: RunRow) -> SLOTracker:
    sc = ScenarioDefinition.model_validate(run.definition)
    rows = {svc: repo.run_metrics(run.id, svc) for svc in sorted({s.service for s in sc.slos})}
    return evaluate_rows(sc.slos, run.tick_s, sc.duration_s, rows)


def slo_table(repo: Repository, runs: list[RunRow]) -> list[dict]:
    """Flat rows (one per run x SLO) for comparison reports."""
    out = []
    for r in runs:
        for st in evaluate_run(repo, r).statuses():
            out.append({"run_id": r.id, **st.as_dict()})
    return out
