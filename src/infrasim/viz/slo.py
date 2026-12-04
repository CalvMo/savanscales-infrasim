"""Plotly figure for SLO error-budget burn-down."""
from __future__ import annotations

import plotly.graph_objects as go

from ..slo.tracker import SLOTracker
from .compare import PALETTE
from .figures import _LAYOUT


def budget_figure(tracker: SLOTracker) -> go.Figure:
    fig = go.Figure()
    for i, slo in enumerate(tracker.slos):
        pts = tracker.series[slo.id]
        fig.add_trace(go.Scatter(x=[t / 60 for t, _ in pts], y=[max(r, -100.0) for _, r in pts], mode="lines", name=slo.id,
                                 line=dict(color=PALETTE[i % len(PALETTE)]),
                                 hovertemplate="%{y:.0f}% budget left at %{x:.0f} min<extra>" + slo.id + "</extra>"))
    fig.add_hline(y=0, line_dash="dot", line_color="#d64545")
    fig.update_layout(**_LAYOUT, xaxis_title="sim minutes", yaxis_title="error budget remaining %", height=300)
    return fig
