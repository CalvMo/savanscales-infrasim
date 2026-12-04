"""PDF rendering of a comparison report (reportlab; no browser or image-export dependency)."""
from __future__ import annotations

from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.graphics.charts.barcharts import VerticalBarChart
from reportlab.graphics.charts.legends import Legend
from reportlab.graphics.charts.lineplots import LinePlot
from reportlab.graphics.shapes import Drawing, String
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from .comparison import RunComparison
from .viz.compare import PALETTE

W = landscape(A4)[0] - 30 * mm


def _legend(cmp: RunComparison, x: float, y: float) -> Legend:
    lg = Legend()
    lg.x, lg.y, lg.fontSize, lg.alignment, lg.dxTextSpace = x, y, 7, "right", 4
    lg.deltay = 11
    lg.colorNamePairs = [(colors.HexColor(PALETTE[i % len(PALETTE)]), f"#{r.id} {r.scenario_name}"[:30]) for i, r in enumerate(cmp.runs)]
    return lg


def _bars(cmp: RunComparison, attr: str, title: str, scale: float = 1.0) -> Drawing:
    sids = cmp.service_ids()
    d = Drawing(W, 190)
    d.add(String(0, 178, title, fontSize=10, fontName="Helvetica-Bold"))
    ch = VerticalBarChart()
    ch.x, ch.y, ch.width, ch.height = 45, 45, W - 230, 105
    ch.data = [[next((getattr(s, attr) * scale for s in cmp.services if s.run_id == r.id and s.service_id == sid), 0)
                for sid in sids] for r in cmp.runs]
    ch.categoryAxis.categoryNames = sids
    ch.categoryAxis.labels.fontSize = 7
    ch.categoryAxis.labels.angle, ch.categoryAxis.labels.dy, ch.categoryAxis.labels.boxAnchor = 20, -8, "ne"
    ch.valueAxis.labels.fontSize = 7
    ch.valueAxis.valueMin = 0
    if attr == "availability_pct":
        ch.valueAxis.valueMax = 100
    for i in range(len(cmp.runs)):
        ch.bars[i].fillColor = colors.HexColor(PALETTE[i % len(PALETTE)])
        ch.bars[i].strokeColor = None
    d.add(ch)
    d.add(_legend(cmp, W - 175, 140))
    return d


def _overlay(cmp: RunComparison, series: dict, component: str, metric: str) -> Drawing:
    d = Drawing(W, 200)
    d.add(String(0, 188, f"{component} - {metric}", fontSize=10, fontName="Helvetica-Bold"))
    lp = LinePlot()
    lp.x, lp.y, lp.width, lp.height = 45, 30, W - 230, 140
    lp.data = [list(zip([x / 60 for x in series[r.id][0]], series[r.id][1])) for r in cmp.runs]
    for i in range(len(cmp.runs)):
        lp.lines[i].strokeColor = colors.HexColor(PALETTE[i % len(PALETTE)])
        lp.lines[i].strokeWidth = 1.2
    lp.xValueAxis.labels.fontSize = lp.yValueAxis.labels.fontSize = 7
    lp.xValueAxis.valueMin = 0
    d.add(lp)
    d.add(String(W / 2, 8, "sim minutes", fontSize=7))
    d.add(_legend(cmp, W - 175, 140))
    return d


def _table(head: list[str], rows: list[list[str]], widths=None) -> Table:
    st = getSampleStyleSheet()["BodyText"]
    st.fontSize, st.leading = 7.5, 9
    data = [head] + [[Paragraph(escape(c), st) for c in r] for r in rows]
    t = Table(data, colWidths=widths, repeatRows=1)
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f4f6fb")), ("FONTSIZE", (0, 0), (-1, -1), 7.5),
                           ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                           ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#d5d9e6"))]))
    return t


def render_pdf(cmp: RunComparison, generated: str, series: dict, component: str, metric: str,
               findings: list[str], configs: dict[int, str], heads: dict[int, dict[str, float]], fmt_rows: list[list[str]],
               slo_rows: list[list[str]] | None = None) -> bytes:
    ss = getSampleStyleSheet()
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=15 * mm, rightMargin=15 * mm, topMargin=14 * mm, bottomMargin=14 * mm,
                            title="InfraSim comparison report", author="InfraSim")
    ref = cmp.reference
    story = [Paragraph("InfraSim comparison report", ss["Title"]),
             Paragraph(f"Generated {generated} - reference run #{ref.id}", ss["Normal"]), Spacer(1, 6),
             Paragraph("Findings", ss["Heading2"])]
    story += [Paragraph(escape(f), ss["BodyText"], bulletText="-") for f in findings]
    story += [Paragraph("Runs", ss["Heading2"]),
              _table(["Run", "Scenario", "Seed", "Sim min", "Checksum", "Configuration"],
                     [[f"#{r.id}{' (ref)' if r.id == ref.id else ''}", r.scenario_name, str(r.seed), f"{r.sim_time / 60:.0f}",
                       r.checksum[:12], configs[r.id]] for r in cmp.runs], [40, 110, 35, 40, 70, W - 295]),
              Paragraph("Headline", ss["Heading2"]),
              _table(["Run", "Worst availability", "Total downtime (min)", "Lost requests"],
                     [[f"#{r.id}", f"{heads[r.id]['worst availability']:.1f}%", f"{heads[r.id]['total downtime (min)']:.0f}",
                       f"{heads[r.id]['lost requests']:,.0f}"] for r in cmp.runs]),
              Spacer(1, 8)]
    for chart in (_bars(cmp, "availability_pct", "Availability %"), _bars(cmp, "downtime_s", "Downtime (min)", 1 / 60),
                  _bars(cmp, "lost_requests", "Lost requests"), _overlay(cmp, series, component, metric)):
        story.append(KeepTogether([chart]))
    if slo_rows:
        story += [Paragraph("SLO compliance", ss["Heading2"]),
                  _table(["Run", "SLO", "Service", "Objective", "Measured", "Budget used", "State"], slo_rows)]
    story += [Paragraph("Per-service impact", ss["Heading2"]),
              _table(["Service", "Run", "Avail.", "d pts", "Down (min)", "d min", "Peak ms", "Lost req", "d lost"], fmt_rows)]
    doc.build(story)
    return buf.getvalue()
