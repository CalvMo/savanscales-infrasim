"""Plotly figures for multi-run comparison."""
from __future__ import annotations

import plotly.graph_objects as go

from ..comparison import RunComparison
from .figures import _LAYOUT

PALETTE = ["#3b5bdb", "#e8590c", "#2f9e44", "#ae3ec9", "#0c8599", "#c2255c"]


def _grouped(cmp: RunComparison, field: str, ytitle: str, scale: float = 1.0) -> go.Figure:
    fig = go.Figure()
    sids = cmp.service_ids()
    for i, run in enumerate(cmp.runs):
        by = {d.service_id: d for d in cmp.services if d.run_id == run.id}
        fig.add_trace(go.Bar(name=cmp.label(run), x=sids, y=[getattr(by[s], field) * scale if s in by else None for s in sids],
                             marker_color=PALETTE[i % len(PALETTE)]))
    fig.update_layout(**_LAYOUT, barmode="group", yaxis_title=ytitle, height=300)
    return fig


def availability_figure(cmp: RunComparison) -> go.Figure:
    fig = _grouped(cmp, "availability_pct", "availability %")
    lo = min((d.availability_pct for d in cmp.services), default=100)
    fig.update_yaxes(range=[max(0, lo - 5), 100.5])
    return fig


def downtime_figure(cmp: RunComparison) -> go.Figure:
    return _grouped(cmp, "downtime_s", "downtime (min)", 1 / 60)


def lost_requests_figure(cmp: RunComparison) -> go.Figure:
    return _grouped(cmp, "lost_requests", "lost requests")


def overlay_figure(cmp: RunComparison, series: dict[int, tuple[list[float], list[float]]], component: str, metric: str) -> go.Figure:
    fig = go.Figure()
    for i, run in enumerate(cmp.runs):
        xs, ys = series[run.id]
        fig.add_trace(go.Scatter(x=[x / 60 for x in xs], y=ys, mode="lines", name=cmp.label(run),
                                 line=dict(color=PALETTE[i % len(PALETTE)], dash="solid" if i == 0 else "dot" if i % 2 else "dash")))
    fig.update_layout(**_LAYOUT, title=dict(text=f"{component} · {metric}", font=dict(size=13)), xaxis_title="sim minutes", height=320)
    if metric == "response_ms":
        fig.update_yaxes(type="log")
    return fig
