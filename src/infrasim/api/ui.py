"""HTMX dashboard: full page plus polled partials."""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from ..domain.models import ComponentKind
from ..engine.analysis import service_impacts
from ..events.models import Severity
from ..faults.models import FaultSpec, FaultType
from ..viz import figures

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
DEFAULT_METRICS = ["cpu_pct", "memory_pct", "disk_pct"]


def _st(request: Request):
    return request.app.state.sim


def _ctx(request: Request, **extra) -> dict:
    st = _st(request)
    e = st.engine
    return {"request": request, "e": e, "scenarios": [s.name for s in st.repo.list_scenarios()],
            "components": sorted(e.topology.components), "fault_types": [t.value for t in FaultType], **extra}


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
        case _: raise HTTPException(404, "unknown action")
    return templates.TemplateResponse(request, "partials/status.html", _ctx(request))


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


@router.get("/ui/events", response_class=HTMLResponse)
def events(request: Request, min_severity: int = 0):
    e = _st(request).engine
    evs = list(reversed(e.log.query(Severity(min(max(min_severity, 0), 4)), limit=60)))
    return templates.TemplateResponse(request, "partials/events.html", {"request": request, "events": evs, "Severity": Severity})


@router.get("/ui/runs", response_class=HTMLResponse)
def runs(request: Request):
    return templates.TemplateResponse(request, "partials/runs.html", {"request": request, "runs": _st(request).repo.list_runs()})
