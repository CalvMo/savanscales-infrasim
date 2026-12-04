"""HTMX dashboard: full page plus polled partials."""
from __future__ import annotations

from pathlib import Path

from pydantic import ValidationError
from fastapi import APIRouter, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from ..comparison import ComparisonError, compare_runs, metric_overlay
from ..domain.models import ComponentKind
from ..engine.analysis import service_impacts
from ..events.models import Severity
from ..domain.topology import TopologyError
from ..faults.models import FaultSpec, FaultType
from ..mitigations.models import MitigationSpec, MitigationType
from ..schedules import ReportSchedule, ScheduleError
from ..scenarios.io import MAX_BYTES, ScenarioImportError, import_scenario
from ..telemetry.generator import Sample
from ..viz import compare as cmpfig
from ..viz import figures
from ..viz.slo import budget_figure

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
DEFAULT_METRICS = ["cpu_pct", "memory_pct", "disk_pct"]


def _st(request: Request):
    return request.app.state.sim


def _ctx(request: Request, **extra) -> dict:
    st = _st(request)
    e = st.engine
    return {"request": request, "e": e, "scenarios": [s.name for s in st.repo.list_scenarios()],
            "components": sorted(e.topology.components), "fault_types": [t.value for t in FaultType],
            "mitigation_types": [t.value for t in MitigationType], "error": "", **extra}


@router.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(request, "index.html", _ctx(request))


@router.get("/ui/status", response_class=HTMLResponse)
def status(request: Request):
    return templates.TemplateResponse(request, "partials/status.html", _ctx(request))


@router.post("/ui/action/{name}", response_class=HTMLResponse)
async def action(name: str, request: Request):
    st = _st(request)
    form = await request.form()
    r = st.runner
    error = ""
    match name:
        case "start": r.start()
        case "pause": r.pause()
        case "step": r.pause(); st.engine.step(int(form.get("n", 1)))
        case "run": r.pause(); st.engine.run_to_completion()
        case "reset": r.reset()
        case "speed": r.set_speed(float(form.get("speed", 60)))
        case "load": st.load(str(form["scenario"]))
        case "save": st.repo.save_run(st.engine)
        case "inject":
            spec = FaultSpec(id=f"manual-{len(st.engine.faults.instances) + 1}", type=FaultType(str(form["type"])),
                             target=str(form["target"]), severity=float(form.get("severity", 1)),
                             ramp_s=float(form.get("ramp_s", 0)))
            st.engine.inject_fault(spec)
        case "recover": st.engine.recover_fault(str(form["fault_id"]))
        case "mitigate":
            e = st.engine
            try:
                value = str(form.get("value", "")).strip()
                spec = MitigationSpec(id=f"mit-{len(e.mitigations.instances) + 1}", type=MitigationType(str(form["type"])),
                                      target=str(form.get("target", "")) or None, value=float(value) if value else None,
                                      delay_s=float(form.get("delay_s") or 0))
                e.apply_mitigation(spec)
            except ValidationError as exc:
                error = "; ".join(err["msg"].removeprefix("Value error, ") for err in exc.errors())
            except (TopologyError, ValueError) as exc:
                error = str(exc)
        case _: raise HTTPException(404, "unknown action")
    return templates.TemplateResponse(request, "partials/status.html", _ctx(request, error=error))


@router.get("/ui/topology", response_class=HTMLResponse)
def topology(request: Request):
    return templates.TemplateResponse(request, "partials/plot.html",
                                      {"request": request, "div": "topo", "fig": figures.topology_figure(_st(request).engine).to_json(), "clickable": True})


@router.get("/ui/chart", response_class=HTMLResponse)
def chart(request: Request, component: str = "", metrics: str = ""):
    e = _st(request).engine
    if component not in e.topology.components:
        component = next((c for c in e.topology.eval_order if e.topology.components[c].kind is ComponentKind.DATABASE), e.topology.eval_order[0])
    ms = [m for m in metrics.split(",") if m] or DEFAULT_METRICS
    return templates.TemplateResponse(request, "partials/plot.html",
                                      {"request": request, "div": "chart", "fig": figures.metric_figure(e, component, ms).to_json()})


@router.get("/ui/services-chart", response_class=HTMLResponse)
def services_chart(request: Request):
    return templates.TemplateResponse(request, "partials/plot.html",
                                      {"request": request, "div": "svcplot", "fig": figures.services_figure(_st(request).engine).to_json()})


@router.get("/ui/timeline", response_class=HTMLResponse)
def timeline(request: Request):
    return templates.TemplateResponse(request, "partials/plot.html",
                                      {"request": request, "div": "tl", "fig": figures.timeline_figure(_st(request).engine).to_json()})


@router.get("/ui/services", response_class=HTMLResponse)
def services(request: Request):
    e = _st(request).engine
    latest = e.latest().samples
    return templates.TemplateResponse(request, "partials/services.html",
                                      {"request": request, "impacts": service_impacts(e), "latest": latest, "e": e})


@router.get("/ui/slos", response_class=HTMLResponse)
def slos(request: Request):
    return templates.TemplateResponse(request, "partials/slos.html", {"request": request, "statuses": _st(request).engine.slo.statuses()})


@router.get("/ui/slo-chart", response_class=HTMLResponse)
def slo_chart(request: Request):
    tr = _st(request).engine.slo
    if not tr.slos:
        return HTMLResponse('<span class="mut">No SLOs in this scenario.</span>')
    return templates.TemplateResponse(request, "partials/plot.html", {"request": request, "div": "slochart", "fig": budget_figure(tr).to_json()})


@router.get("/ui/events", response_class=HTMLResponse)
def events(request: Request, min_severity: int = 0):
    e = _st(request).engine
    evs = list(reversed(e.log.query(Severity(min(max(min_severity, 0), 4)), limit=60)))
    return templates.TemplateResponse(request, "partials/events.html", {"request": request, "events": evs, "Severity": Severity})


@router.get("/ui/runs", response_class=HTMLResponse)
def runs(request: Request):
    return templates.TemplateResponse(request, "partials/runs.html", {"request": request, "runs": _st(request).repo.list_runs()})


@router.get("/ui/scenarios", response_class=HTMLResponse)
def scenarios(request: Request, message: str = "", ok: bool = True):
    return templates.TemplateResponse(request, "partials/scenarios.html",
                                      {"request": request, "scenarios": _st(request).repo.list_scenarios(), "message": message, "ok": ok})


@router.post("/ui/scenarios/import", response_class=HTMLResponse)
async def import_form(request: Request, file: UploadFile, overwrite: str = ""):
    st = _st(request)
    try:
        sc = import_scenario(await file.read(MAX_BYTES + 1))
        if st.repo.get_scenario(sc.name) and not overwrite:
            msg, ok = f"'{sc.name}' already exists - tick overwrite to replace it", False
        else:
            st.repo.save_scenario(sc)
            msg, ok = f"Imported '{sc.name}'", True
    except ScenarioImportError as exc:
        msg, ok = str(exc), False
    return templates.TemplateResponse(request, "partials/scenarios.html",
                                      {"request": request, "scenarios": st.repo.list_scenarios(), "message": msg, "ok": ok})


@router.get("/ui/compare", response_class=HTMLResponse)
def compare(request: Request, run: list[int] = Query(default=[]), component: str = "", metric: str = "response_ms"):
    st = _st(request)
    ctx = {"request": request, "error": "", "metrics": Sample.METRICS}
    try:
        cmp = compare_runs(st.repo, sorted(run))  # oldest selected run is the reference
    except ComparisonError as exc:
        return templates.TemplateResponse(request, "partials/compare.html", {**ctx, "error": str(exc)})
    comps = cmp.component_ids()
    if component not in comps:
        component = next((s for s in cmp.service_ids() if s in comps), comps[0])
    series = metric_overlay(st.repo, cmp, component, metric if metric in Sample.METRICS else "response_ms")
    figs = {"cmp_avail": cmpfig.availability_figure(cmp), "cmp_down": cmpfig.downtime_figure(cmp),
            "cmp_lost": cmpfig.lost_requests_figure(cmp),
            "cmp_overlay": cmpfig.overlay_figure(cmp, series, component, metric)}
    return templates.TemplateResponse(request, "partials/compare.html", {
        **ctx, "cmp": cmp, "figs": {k: f.to_json() for k, f in figs.items()}, "components": comps,
        "component": component, "metric": metric, "run_ids": [r.id for r in cmp.runs]})


def _schedules_view(request: Request, message: str = "", ok: bool = True):
    st = _st(request)
    return templates.TemplateResponse(request, "partials/schedules.html", {
        "request": request, "schedules": st.repo.list_schedules(), "reports": st.repo.list_reports()[:12],
        "scenarios": [s.name for s in st.repo.list_scenarios()], "message": message, "ok": ok})


@router.get("/ui/schedules", response_class=HTMLResponse)
def schedules(request: Request):
    return _schedules_view(request)


@router.post("/ui/schedules", response_class=HTMLResponse)
async def create_schedule(request: Request):
    form = await request.form()
    try:
        sched = ReportSchedule(name=str(form.get("name", "")).strip(), scenarios=form.getlist("scenarios"),
                               interval_s=float(form.get("interval_min") or 60) * 60, formats=form.getlist("formats") or ["html"],
                               keep=int(form.get("keep") or 10))
        _st(request).scheduler.upsert(sched)
        msg, ok = f"Schedule '{sched.name}' saved; first run in {sched.interval_s / 60:g} min", True
    except (ValidationError, ScheduleError, ValueError) as exc:
        msg, ok = (exc.errors()[0]["msg"] if isinstance(exc, ValidationError) else str(exc)), False
    return _schedules_view(request, msg, ok)


@router.post("/ui/schedules/{name}/{action}", response_class=HTMLResponse)
def schedule_action(name: str, action: str, request: Request):
    st = _st(request)
    msg, ok = "", True
    try:
        match action:
            case "run":
                st.scheduler.run_now(name)
                msg = f"'{name}' ran; reports generated"
            case "toggle":
                row = st.repo.get_schedule(name)
                st.scheduler.set_enabled(name, not row.enabled)
            case "delete":
                st.repo.delete_schedule(name)
            case _:
                raise HTTPException(404, "unknown action")
    except KeyError:
        msg, ok = "schedule not found", False
    except ScheduleError as exc:
        msg, ok = str(exc), False
    return _schedules_view(request, msg, ok)

