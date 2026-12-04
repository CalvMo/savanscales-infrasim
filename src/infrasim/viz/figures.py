"""Plotly figure builders (return Plotly figure objects; callers serialise with .to_json())."""
from __future__ import annotations

import plotly.graph_objects as go

from ..domain.models import ComponentKind, HealthStatus
from ..engine.simulation import SimulationEngine

STATUS_COLOR = {HealthStatus.HEALTHY: "#2e9e5b", HealthStatus.DEGRADED: "#e0a526", HealthStatus.DOWN: "#d64545"}
KIND_SYMBOL = {
    ComponentKind.SERVER: "square", ComponentKind.NETWORK_DEVICE: "diamond", ComponentKind.DATABASE: "hexagon",
    ComponentKind.STORAGE: "pentagon", ComponentKind.APPLICATION: "circle", ComponentKind.BUSINESS_SERVICE: "star",
}
_LAYOUT = dict(margin=dict(l=40, r=20, t=30, b=40), paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
               font=dict(size=12, color="#8a93a6"), legend=dict(orientation="h", y=-0.2))


def topology_figure(engine: SimulationEngine) -> go.Figure:
    topo = engine.topology
    depth = topo.depth()
    layers: dict[int, list[str]] = {}
    for cid in sorted(topo.components, key=lambda c: (topo.components[c].kind.value, c)):
        layers.setdefault(depth[cid], []).append(cid)
    pos: dict[str, tuple[float, float]] = {}
    for d, ids in layers.items():
        for i, cid in enumerate(ids):
            pos[cid] = ((i + 0.5) / len(ids) * 10, -float(d))
    tick = engine.latest()
    healthy_x, healthy_y, bad_x, bad_y = [], [], [], []
    for a, b in topo.graph.edges:
        hit = tick.samples[b].impairment > 0 and tick.samples[a].impairment > 0
        xs, ys = (bad_x, bad_y) if hit else (healthy_x, healthy_y)
        xs += [pos[a][0], pos[b][0], None]
        ys += [pos[a][1], pos[b][1], None]
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=healthy_x, y=healthy_y, mode="lines", line=dict(width=0.6, color="rgba(130,130,130,.35)"),
                             hoverinfo="skip", showlegend=False))
    fig.add_trace(go.Scatter(x=bad_x, y=bad_y, mode="lines", line=dict(width=1.6, color="rgba(214,69,69,.7)"),
                             hoverinfo="skip", showlegend=False))
    for kind in ComponentKind:
        ids = [c for c in topo.components if topo.components[c].kind is kind]
        if not ids:
            continue
        s = [tick.samples[c] for c in ids]
        fig.add_trace(go.Scatter(
            x=[pos[c][0] for c in ids], y=[pos[c][1] for c in ids], mode="markers+text", name=kind.value.replace("_", " "),
            text=ids, textposition="bottom center", textfont=dict(size=9), customdata=ids,
            marker=dict(size=18, symbol=KIND_SYMBOL[kind], color=[STATUS_COLOR[x.status] for x in s],
                        line=dict(width=1.5, color="rgba(60,60,60,.8)")),
            hovertext=[f"<b>{topo.components[c].name}</b><br>{x.status.value} (impairment {x.impairment:.0%})<br>"
                       f"CPU {x.cpu_pct:.0f}% · mem {x.memory_pct:.0f}% · disk {x.disk_pct:.0f}%<br>"
                       f"response {x.response_ms:.0f} ms · errors {x.error_pct:.0f}%<br>"
                       f"load {x.utilization_pct:.0f}% of capacity" + (f" · retries x{x.retry_factor:.1f}" if x.retry_factor > 1.05 else "") for c, x in zip(ids, s)],
            hoverinfo="text"))
    fig.update_layout(**_LAYOUT, xaxis=dict(visible=False), yaxis=dict(visible=False), height=520, clickmode="event")
    return fig


def metric_figure(engine: SimulationEngine, component_id: str, metrics: list[str]) -> go.Figure:
    fig = go.Figure()
    for m in metrics:
        xs, ys = engine.series(component_id, m)
        fig.add_trace(go.Scatter(x=[x / 60 for x in xs], y=ys, mode="lines", name=m))
    for inst in engine.faults.instances.values():
        if inst.started_at is not None and inst.spec.target == component_id:
            end = inst.cleared_at if inst.cleared_at is not None else engine.now
            fig.add_vrect(x0=inst.started_at / 60, x1=end / 60, fillcolor="rgba(214,69,69,.12)", line_width=0,
                          annotation_text=inst.spec.id, annotation_position="top left")
    fig.update_layout(**_LAYOUT, title=dict(text=component_id, font=dict(size=13)), xaxis_title="sim minutes", height=300)
    return fig


def services_figure(engine: SimulationEngine, metric: str = "response_ms") -> go.Figure:
    fig = go.Figure()
    for comp in engine.topology.by_kind(ComponentKind.BUSINESS_SERVICE):
        xs, ys = engine.series(comp.id, metric)
        fig.add_trace(go.Scatter(x=[x / 60 for x in xs], y=ys, mode="lines", name=comp.name, line_shape="hv"))
    fig.update_layout(**_LAYOUT, xaxis_title="sim minutes", yaxis_title=metric, height=300)
    if metric == "response_ms":
        fig.update_yaxes(type="log")
    return fig


def timeline_figure(engine: SimulationEngine) -> go.Figure:
    """Incident timeline: fault windows and per-service status bands."""
    fig = go.Figure()
    rows: list[str] = []
    dt = engine.tick_s
    for inst in engine.faults.instances.values():
        if inst.started_at is None:
            continue
        label = f"fault {inst.spec.id} → {inst.spec.target}"
        rows.append(label)
        end = inst.cleared_at if inst.cleared_at is not None else engine.now
        fig.add_trace(go.Bar(y=[label], x=[(end - inst.started_at) / 60], base=[inst.started_at / 60], orientation="h",
                             marker_color="#7a5cc4", name="fault", showlegend=False,
                             hovertext=f"{inst.spec.type.value} ({inst.state.value})", hoverinfo="text"))
        if inst.cleared_at is not None:
            rec_end = inst.resolved_at if inst.resolved_at is not None else engine.now
            fig.add_trace(go.Bar(y=[label], x=[(rec_end - inst.cleared_at) / 60], base=[inst.cleared_at / 60], orientation="h",
                                 marker_color="#9ec9e8", name="recovery", showlegend=False, hoverinfo="skip"))
    for comp in engine.topology.by_kind(ComponentKind.BUSINESS_SERVICE):
        label = f"service {comp.id}"
        rows.append(label)
        for status in (HealthStatus.DEGRADED, HealthStatus.DOWN):
            segs = _segments([(tk.ts, tk.samples[comp.id].status is status) for tk in engine.history], dt)
            for start, length in segs:
                fig.add_trace(go.Bar(y=[label], x=[length / 60], base=[start / 60], orientation="h",
                                     marker_color=STATUS_COLOR[status], showlegend=False,
                                     hovertext=f"{status.value}", hoverinfo="text"))
    fig.update_layout(**_LAYOUT, barmode="overlay", xaxis_title="sim minutes", height=max(220, 40 * len(rows) + 90))
    fig.update_yaxes(categoryorder="array", categoryarray=list(reversed(rows)))
    return fig


def _segments(flags: list[tuple[float, bool]], dt: float) -> list[tuple[float, float]]:
    out, start = [], None
    for ts, on in flags:
        if on and start is None:
            start = ts
        elif not on and start is not None:
            out.append((start, ts - start))
            start = None
    if start is not None:
        out.append((start, flags[-1][0] + dt - start))
    return out
