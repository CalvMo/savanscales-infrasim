"""REST API."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field, ValidationError

from ..mitigations.models import MitigationSpec, MitigationType

from ..report import build_report
from ..slo.evaluate import evaluate_run
from ..schedules import ReportSchedule, ScheduleError
from ..comparison import ComparisonError, compare_runs, metric_overlay
from ..domain.impact import simulate_failure
from ..domain.topology import Topology, TopologyError
from ..engine.analysis import service_impacts
from ..engine.simulation import SimulationEngine
from ..events.models import Severity
from ..faults.models import FaultSpec
from ..scenarios.io import MAX_BYTES, ScenarioImportError, export_scenario, filename_for, import_scenario
from ..scenarios.models import ScenarioDefinition
from ..telemetry.generator import Sample
from .state import AppState

router = APIRouter()


def get_state(request: Request) -> AppState:
    return request.app.state.sim


S = Annotated[AppState, Depends(get_state)]


def _status(st: AppState) -> dict:
    e = st.engine
    return {"scenario": e.scenario.name, "status": e.status.value, "sim_time_s": e.now, "duration_s": e.duration,
            "tick_s": e.tick_s, "speed": e.speed, "seed": e.seed, "ticks": len(e.history), "events": len(e.log.events),
            "active_faults": [i.spec.id for i in e.faults.active()],
            "mitigations": len(e.mitigations.instances), "admit_fraction": e.mitigations.admit,
            "retries_override": e.mitigations.retries_override}


# -- scenarios ---------------------------------------------------------------
@router.get("/scenarios")
def list_scenarios(st: S):
    return [{"name": s.name, "description": s.description, "seed": s.seed, "duration_s": s.duration_s,
             "components": len(s.topology.components), "faults": len(s.faults)} for s in st.repo.list_scenarios()]


@router.post("/scenarios/import", status_code=201)
async def import_scenario_file(file: UploadFile, st: S, overwrite: bool = False):
    """Import a scenario JSON file (multipart field `file`). 409 if the name exists and overwrite=false."""
    data = await file.read(MAX_BYTES + 1)
    try:
        sc = import_scenario(data)
    except ScenarioImportError as exc:
        raise HTTPException(422, str(exc)) from exc
    if st.repo.get_scenario(sc.name) and not overwrite:
        raise HTTPException(409, f"scenario '{sc.name}' already exists (use overwrite=true)")
    st.repo.save_scenario(sc)
    return {"name": sc.name, "components": len(sc.topology.components), "faults": len(sc.faults)}


@router.get("/scenarios/{name}/export")
def export_scenario_file(name: str, st: S):
    sc = st.repo.get_scenario(name)
    if sc is None:
        raise HTTPException(404, "scenario not found")
    return Response(export_scenario(sc), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{filename_for(sc)}.infrasim.json"'})


@router.get("/scenarios/{name}")
def get_scenario(name: str, st: S):
    sc = st.repo.get_scenario(name)
    if sc is None:
        raise HTTPException(404, "scenario not found")
    return sc


@router.post("/scenarios", status_code=201)
def save_scenario(sc: ScenarioDefinition, st: S):
    try:
        Topology(sc.topology)
    except TopologyError as exc:
        raise HTTPException(422, str(exc)) from exc
    st.repo.save_scenario(sc)
    return {"name": sc.name}


@router.delete("/scenarios/{name}")
def delete_scenario(name: str, st: S):
    if not st.repo.delete_scenario(name):
        raise HTTPException(404, "scenario not found")
    return {"deleted": name}


# -- simulation control ---------------------------------------------------------
class LoadRequest(BaseModel):
    scenario: str
    seed: int | None = None


@router.post("/simulation/load")
def load(req: LoadRequest, st: S):
    try:
        st.load(req.scenario, req.seed)
    except KeyError:
        raise HTTPException(404, "scenario not found") from None
    return _status(st)


@router.get("/simulation")
def status(st: S):
    return _status(st)


@router.post("/simulation/start")
def start(st: S):
    st.runner.start()
    return _status(st)


@router.post("/simulation/pause")
def pause(st: S):
    st.runner.pause()
    return _status(st)


@router.post("/simulation/resume")
def resume(st: S):
    st.runner.resume()
    return _status(st)


@router.post("/simulation/step")
def step(st: S, n: int = 1):
    st.runner.pause()
    st.engine.step(n)
    return _status(st)


@router.post("/simulation/run")
def run_all(st: S):
    st.runner.pause()
    st.engine.run_to_completion()
    return _status(st)


@router.post("/simulation/reset")
def reset(st: S, seed: int | None = None):
    st.runner.reset(seed)
    return _status(st)


class SpeedRequest(BaseModel):
    speed: float = Field(gt=0, le=100_000)


@router.post("/simulation/speed")
def speed(req: SpeedRequest, st: S):
    st.runner.set_speed(req.speed)
    return _status(st)


@router.post("/simulation/save", status_code=201)
def save_run(st: S):
    return {"run_id": st.repo.save_run(st.engine)}


# -- faults ------------------------------------------------------------------
def _fault_json(i) -> dict:
    return {**i.spec.model_dump(mode="json"), "state": i.state.value, "started_at": i.started_at,
            "cleared_at": i.cleared_at, "resolved_at": i.resolved_at}


@router.get("/faults")
def list_faults(st: S):
    return [_fault_json(i) for i in st.engine.faults.instances.values()]


@router.post("/faults", status_code=201)
def inject(spec: FaultSpec, st: S):
    try:
        return _fault_json(st.engine.inject_fault(spec))
    except TopologyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/faults/{fault_id}/recover")
def recover(fault_id: str, st: S):
    try:
        return _fault_json(st.engine.recover_fault(fault_id))
    except KeyError:
        raise HTTPException(404, "fault not found") from None


# -- mitigations ----------------------------------------------------------------
class MitigationRequest(BaseModel):
    id: str | None = None
    type: MitigationType
    target: str | None = None
    value: float | None = None
    delay_s: float = Field(0, ge=0)


def _mitigation_json(i) -> dict:
    return {**i.spec.model_dump(mode="json"), "state": i.state.value, "applied_at": i.applied_at,
            "description": i.spec.describe()}


@router.get("/mitigations")
def list_mitigations(st: S):
    return [_mitigation_json(i) for i in st.engine.mitigations.instances.values()]


@router.post("/mitigations", status_code=201)
def apply_mitigation(req: MitigationRequest, st: S):
    """Apply a mitigation now. It is recorded in the run, so saved runs replay it exactly."""
    e = st.engine
    try:
        spec = MitigationSpec(id=req.id or f"mit-{len(e.mitigations.instances) + 1}", type=req.type, target=req.target,
                              value=req.value, delay_s=req.delay_s)
        return _mitigation_json(e.apply_mitigation(spec))
    except ValidationError as exc:
        raise HTTPException(422, "; ".join(err["msg"] for err in exc.errors())) from exc
    except TopologyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


# -- autoscaling ------------------------------------------------------------------
@router.get("/autoscaling")
def autoscaling(st: S):
    """Policies, per-target action counts and the current capacity factor of every scaled component."""
    e = st.engine
    return {"policies": [p.model_dump(mode="json") for p in e.scenario.autoscaling],
            "targets": e.autoscaler.summary(),
            "capacity_scale": {c: round(v, 3) for c, v in e.mitigations.capacity_scale(e.now).items()}}


# -- topology & state --------------------------------------------------------------
@router.get("/topology")
def topology(st: S):
    return st.engine.topology.definition


def _sample_json(s: Sample) -> dict:
    return {"ts": s.ts, **{m: getattr(s, m) for m in Sample.METRICS}, "status": s.status.value}


@router.get("/state")
def state(st: S):
    tk = st.engine.latest()
    return {**_status(st), "components": {c: _sample_json(s) | {"root_causes": sorted(tk.root_causes[c])}
                                          for c, s in tk.samples.items()}}


@router.get("/components/{cid}/metrics")
def metrics(cid: str, st: S, since_s: float = 0):
    e = st.engine
    try:
        e.topology.require(cid)
    except TopologyError:
        raise HTTPException(404, "component not found") from None
    return [_sample_json(tk.samples[cid]) for tk in e.history if tk.ts >= since_s]


@router.get("/events")
def events(st: S, min_severity: int = 0, component: str | None = None, since_seq: int = 0, limit: int = 200):
    evs = st.engine.log.query(Severity(min(max(min_severity, 0), 4)), component, since_seq, limit)
    return [e.model_dump(mode="json") for e in evs]


@router.get("/impact/{cid}")
def impact(cid: str, st: S):
    """What-if: which components and services are hit if `cid` fails completely."""
    topo = st.engine.topology
    try:
        res = simulate_failure(topo, cid)
    except TopologyError:
        raise HTTPException(404, "component not found") from None
    return {"component": cid, "dependents": sorted(topo.dependents_of(cid)),
            "impaired": {c: {"impairment": round(v, 3), "status": res.status[c].value}
                         for c, v in res.effective.items() if v > 0}}


@router.get("/services/impact")
def services(st: S):
    return [i.as_dict() for i in service_impacts(st.engine)]


# -- persisted runs ----------------------------------------------------------------
def _run_json(r) -> dict:
    return {"id": r.id, "scenario": r.scenario_name, "seed": r.seed, "status": r.status, "sim_time_s": r.sim_time,
            "checksum": r.checksum, "created_at": r.created_at.isoformat(), "summary": r.summary}


@router.get("/runs")
def runs(st: S):
    return [_run_json(r) for r in st.repo.list_runs()]


def _parse_ids(ids: str) -> list[int]:
    try:
        return [int(x) for x in ids.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(422, "ids must be comma-separated integers") from None


@router.get("/runs/compare")
def compare(st: S, ids: str, component: str | None = None, metric: str = "response_ms"):
    """Compare 2-6 saved runs (first id is the reference): per-service deltas, optional metric overlay."""
    try:
        cmp = compare_runs(st.repo, _parse_ids(ids))
        out = cmp.as_dict()
        out["components"] = cmp.component_ids()
        if component:
            series = metric_overlay(st.repo, cmp, component, metric)
            out["overlay"] = {"component": component, "metric": metric,
                              "series": {str(rid): {"ts": xs, "values": ys} for rid, (xs, ys) in series.items()}}
        return out
    except ComparisonError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/runs/compare/report")
def compare_report(st: S, ids: str, format: str = "html", component: str | None = None, metric: str = "response_ms",
                   offline: bool = False):
    """Downloadable comparison report (html with charts, md, or pdf). offline=true embeds plotly.js (~4 MB)."""
    try:
        content, media = build_report(st.repo, _parse_ids(ids), format, component, metric, offline)
    except ComparisonError as exc:
        raise HTTPException(422, str(exc)) from exc
    ext = format
    return Response(content, media_type=f"{media}; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="infrasim-comparison.{ext}"'})


def _schedule_json(row) -> dict:
    return {**row.definition, "next_run_at": row.next_run_at.isoformat() if row.next_run_at else None,
            "last_run_at": row.last_run_at.isoformat() if row.last_run_at else None, "last_error": row.last_error,
            "run_count": row.run_count, "enabled": row.enabled}


def _report_json(r) -> dict:
    return {"id": r.id, "schedule": r.schedule_name, "format": r.fmt, "filename": r.filename, "run_ids": r.run_ids,
            "size_bytes": r.size, "created_at": r.created_at.isoformat()}


@router.get("/schedules")
def schedules(st: S):
    return [_schedule_json(r) for r in st.repo.list_schedules()]


@router.post("/schedules", status_code=201)
def upsert_schedule(sched: ReportSchedule, st: S):
    """Create or replace a schedule; its next run is one interval from now."""
    try:
        st.scheduler.upsert(sched)
    except ScheduleError as exc:
        raise HTTPException(422, str(exc)) from exc
    return _schedule_json(st.repo.get_schedule(sched.name))


@router.post("/schedules/{name}/run")
def run_schedule(name: str, st: S):
    """Execute the schedule now (synchronously) and return the generated reports."""
    try:
        ids = st.scheduler.run_now(name)
    except KeyError:
        raise HTTPException(404, "schedule not found") from None
    except ScheduleError as exc:
        raise HTTPException(422, str(exc)) from exc
    return [_report_json(st.repo.get_report(i)) for i in ids]


@router.post("/schedules/{name}/enabled")
def schedule_enabled(name: str, st: S, value: bool):
    try:
        st.scheduler.set_enabled(name, value)
    except KeyError:
        raise HTTPException(404, "schedule not found") from None
    return _schedule_json(st.repo.get_schedule(name))


@router.delete("/schedules/{name}", status_code=204)
def delete_schedule(name: str, st: S):
    if not st.repo.delete_schedule(name):
        raise HTTPException(404, "schedule not found")


@router.get("/reports")
def reports(st: S, schedule: str | None = None):
    return [_report_json(r) for r in st.repo.list_reports(schedule)]


@router.get("/reports/{report_id}/download")
def download_report(report_id: int, st: S):
    r = st.repo.get_report(report_id)
    if r is None:
        raise HTTPException(404, "report not found")
    media = {"html": "text/html; charset=utf-8", "md": "text/markdown; charset=utf-8", "pdf": "application/pdf"}[r.fmt]
    return Response(r.content, media_type=media, headers={"Content-Disposition": f'attachment; filename="{r.filename}"'})


def _slo_json(tracker, series: bool) -> dict:
    out: dict = {"slos": [s.as_dict() for s in tracker.statuses()]}
    if series:
        out["series"] = {sid: {"ts": [t for t, _ in pts], "remaining_pct": [r for _, r in pts]} for sid, pts in tracker.series.items()}
    return out


@router.get("/slos")
def slos(st: S, series: bool = False):
    """Error-budget status of the active simulation's SLOs (series=true adds the burn-down history)."""
    return _slo_json(st.engine.slo, series)


@router.get("/runs/{run_id}/slos")
def run_slos(run_id: int, st: S, series: bool = False):
    r = st.repo.get_run(run_id)
    if r is None:
        raise HTTPException(404, "run not found")
    return _slo_json(evaluate_run(st.repo, r), series)


@router.get("/runs/{run_id}")
def run(run_id: int, st: S):
    r = st.repo.get_run(run_id)
    if r is None:
        raise HTTPException(404, "run not found")
    return _run_json(r)


@router.get("/runs/{run_id}/events")
def run_events(run_id: int, st: S):
    return [e.model_dump(mode="json") for e in st.repo.run_events(run_id)]


@router.get("/runs/{run_id}/metrics/{cid}")
def run_metrics(run_id: int, cid: str, st: S):
    return [{"ts": m.ts, **{k: getattr(m, k) for k in Sample.METRICS}, "status": m.status} for m in st.repo.run_metrics(run_id, cid)]


@router.post("/runs/{run_id}/replay")
def replay(run_id: int, st: S):
    """Re-execute the stored run from its snapshot and report whether it reproduces exactly."""
    try:
        eng, identical = st.repo.replay(run_id)
    except KeyError:
        raise HTTPException(404, "run not found") from None
    return {"run_id": run_id, "identical": identical, "ticks": len(eng.history)}


@router.get("/runs/{run_id}/export")
def export_run_scenario(run_id: int, st: S):
    """Export a run's scenario snapshot (including manually injected faults) as a reusable scenario file."""
    r = st.repo.get_run(run_id)
    if r is None:
        raise HTTPException(404, "run not found")
    sc = ScenarioDefinition.model_validate(r.definition)
    return Response(export_scenario(sc), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{filename_for(sc)}-run{run_id}.infrasim.json"'})


@router.post("/runs/{run_id}/load")
def load_run(run_id: int, st: S):
    """Load a stored run's scenario snapshot (with its fault timeline) as the active simulation."""
    r = st.repo.get_run(run_id)
    if r is None:
        raise HTTPException(404, "run not found")
    st.load_definition(ScenarioDefinition.model_validate(r.definition), r.seed)
    return _status(st)


@router.delete("/runs/{run_id}")
def delete_run(run_id: int, st: S):
    if not st.repo.delete_run(run_id):
        raise HTTPException(404, "run not found")
    return {"deleted": run_id}
