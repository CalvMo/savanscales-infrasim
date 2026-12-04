"""Comparison report export: a shareable HTML (charts) or Markdown (tables) document for 2-6 runs."""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape

from .comparison import ComparisonError, RunComparison, compare_runs, metric_overlay
from .persistence.db import Repository, RunRow
from .slo.evaluate import slo_table
from .viz import compare as cmpfig

FORMATS = ("html", "md", "pdf")
HEADLINES = ("worst availability", "total downtime (min)", "lost requests")


def describe_config(run: RunRow) -> list[str]:
    """Short human-readable list of the levers a run's scenario pulled."""
    d = run.definition
    parts = [f"{len(d.get('faults', []))} fault(s)"]
    if d.get("fault_generators"):
        parts.append(f"{len(d['fault_generators'])} stochastic generator(s)")
    for s in d.get("demand_surges", []):
        parts.append(f"surge x{s['multiplier']:g} ({s['start_s'] / 60:.0f}-{s['end_s'] / 60:.0f} min)")
    rp = d.get("retry_policy", {})
    if rp.get("max_retries"):
        off = f", disabled at {rp['disable_at_s'] / 60:.0f} min" if rp.get("disable_at_s") is not None else ""
        parts.append(f"{rp['max_retries']} client retries{off}")
    for m in d.get("mitigations", []):
        parts.append(f"mitigation: {m['type']} {m.get('target') or '-'} @ {m['at_s'] / 60:.0f} min")
    if d.get("autoscaling"):
        parts.append(f"{len(d['autoscaling'])} autoscaling polic{'y' if len(d['autoscaling']) == 1 else 'ies'}")
    return parts


def headline(cmp: RunComparison, run: RunRow) -> dict[str, float]:
    rows = [s for s in cmp.services if s.run_id == run.id]
    return {"worst availability": min((s.availability_pct for s in rows), default=100.0),
            "total downtime (min)": sum(s.downtime_s for s in rows) / 60,
            "lost requests": sum(s.lost_requests for s in rows)}


def findings(cmp: RunComparison) -> list[str]:
    """Plain-language conclusions: best/worst run and the biggest per-service improvement vs the reference."""
    heads = {r.id: headline(cmp, r) for r in cmp.runs}
    best = max(cmp.runs, key=lambda r: (heads[r.id]["worst availability"], -heads[r.id]["lost requests"]))
    worst = min(cmp.runs, key=lambda r: (heads[r.id]["worst availability"], -heads[r.id]["lost requests"]))
    out = []
    if heads[best.id] == heads[worst.id]:
        return ["All compared runs have identical service impact."]
    out.append(f"Best outcome: {cmp.label(best)} - worst service availability {heads[best.id]['worst availability']:.1f}%, "
               f"{heads[best.id]['lost requests']:,.0f} lost requests.")
    out.append(f"Worst outcome: {cmp.label(worst)} - worst service availability {heads[worst.id]['worst availability']:.1f}%, "
               f"{heads[worst.id]['lost requests']:,.0f} lost requests.")
    ref = cmp.reference
    others = [d for d in cmp.services if d.run_id != ref.id]
    if others:
        big = max(others, key=lambda d: abs(d.d_availability_pts))
        if abs(big.d_availability_pts) >= 0.05:
            run = next(r for r in cmp.runs if r.id == big.run_id)
            out.append(f"Largest availability change vs reference #{ref.id}: {big.service_id} in {cmp.label(run)} "
                       f"({big.d_availability_pts:+.1f} pts, {big.d_downtime_s / 60:+.0f} min downtime).")
    return out


def _fmt(d) -> dict[str, str]:
    return {"avail": f"{d.availability_pct:.1f}%", "d_avail": f"{d.d_availability_pts:+.1f}", "down": f"{d.downtime_s / 60:.0f}",
            "d_down": f"{d.d_downtime_s / 60:+.0f}", "peak": f"{d.peak_response_ms:.0f}", "lost": f"{d.lost_requests:,.0f}",
            "d_lost": f"{d.d_lost_requests:+,.0f}"}


def _slo_cells(r: dict) -> list[str]:
    return [f"#{r['run_id']}", r["id"], r["service"], f"{r['sli']} >= {r['objective_pct']:g}%", f"{r['sli_pct']:.2f}%",
            f"{r['consumed_pct']:.0f}%", r["state"]]


SLO_HEAD = ["Run", "SLO", "Service", "Objective", "Measured", "Budget used", "State"]


def render_markdown(cmp: RunComparison, generated: str, slo: list[dict] | None = None) -> str:
    L = ["# InfraSim comparison report", "", f"Generated {generated} · reference run: #{cmp.reference.id}", "", "## Findings", ""]
    L += [f"- {f}" for f in findings(cmp)]
    L += ["", "## Runs", "", "| Run | Scenario | Seed | Sim min | Checksum | Configuration |", "|---|---|---|---|---|---|"]
    for r in cmp.runs:
        L.append(f"| #{r.id}{' (ref)' if r.id == cmp.reference.id else ''} | {r.scenario_name} | {r.seed} | {r.sim_time / 60:.0f} "
                 f"| `{r.checksum[:12]}` | {'; '.join(describe_config(r))} |")
    L += ["", "## Headline", "", "| Run | " + " | ".join(HEADLINES) + " |", "|---|---|---|---|"]
    for r in cmp.runs:
        h = headline(cmp, r)
        L.append(f"| #{r.id} | {h['worst availability']:.1f}% | {h['total downtime (min)']:.0f} | {h['lost requests']:,.0f} |")
    L += ["", "## Per-service impact", "", "| Service | Run | Avail. | Δ pts | Down (min) | Δ min | Peak ms | Lost req | Δ lost |",
          "|---|---|---|---|---|---|---|---|---|"]
    for d in cmp.services:
        f = _fmt(d)
        L.append(f"| {d.service_id} | #{d.run_id} | {f['avail']} | {f['d_avail']} | {f['down']} | {f['d_down']} | {f['peak']} | {f['lost']} | {f['d_lost']} |")
    if slo:
        L += ["", "## SLO compliance", "", "| " + " | ".join(SLO_HEAD) + " |", "|" + "---|" * len(SLO_HEAD)]
        L += ["| " + " | ".join(_slo_cells(r)) + " |" for r in slo]
    return "\n".join(L) + "\n"


_CSS = ("body{font:14px/1.5 system-ui,sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;color:#1c2330}"
        "h1{font-size:22px}h2{font-size:16px;margin-top:28px;border-bottom:1px solid #dde;padding-bottom:4px}"
        "table{border-collapse:collapse;width:100%;font-size:13px}th,td{padding:4px 8px;border-bottom:1px solid #eef;text-align:left}"
        "th{background:#f4f6fb}.mut{color:#778}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(460px,1fr));gap:12px}"
        "code{background:#f1f3f9;padding:1px 4px;border-radius:3px}.bad{color:#c92a2a}.good{color:#2b8a3e}")


def _table(head: list[str], rows: list[list[str]]) -> str:
    th = "".join(f"<th>{escape(h)}</th>" for h in head)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><tr>{th}</tr>{body}</table>"


def render_html(cmp: RunComparison, generated: str, overlays: list[str], offline: bool, slo: list[dict] | None = None) -> str:
    ref = cmp.reference
    runs = _table(["Run", "Scenario", "Seed", "Sim min", "Checksum", "Configuration"],
                  [[f"#{r.id}{' (ref)' if r.id == ref.id else ''}", escape(r.scenario_name), str(r.seed), f"{r.sim_time / 60:.0f}",
                    f"<code>{r.checksum[:12]}</code>", escape("; ".join(describe_config(r)))] for r in cmp.runs])
    head_rows = []
    for r in cmp.runs:
        h = headline(cmp, r)
        head_rows.append([f"#{r.id}", f"{h['worst availability']:.1f}%", f"{h['total downtime (min)']:.0f}", f"{h['lost requests']:,.0f}"])
    svc_rows = []
    for d in cmp.services:
        f = _fmt(d)
        cls = "bad" if d.d_availability_pts < -0.05 else "good" if d.d_availability_pts > 0.05 else ""
        svc_rows.append([escape(d.service_id), f"#{d.run_id}", f["avail"], f'<span class="{cls}">{f["d_avail"]}</span>', f["down"],
                         f["d_down"], f["peak"], f["lost"], f["d_lost"]])
    figs = [("Availability", cmpfig.availability_figure(cmp)), ("Downtime", cmpfig.downtime_figure(cmp)),
            ("Lost requests", cmpfig.lost_requests_figure(cmp))]
    charts, first = "", True
    for title, fig in figs:
        js = (True if offline else "cdn") if first else False
        charts += f"<div><h2>{title}</h2>{fig.to_html(full_html=False, include_plotlyjs=js)}</div>"
        first = False
    charts += "".join(overlays)
    slo_html = ""
    if slo:
        rows = [[escape(c) if i != 6 else f'<span class="{"bad" if c != "ok" else "good"}">{escape(c)}</span>'
                 for i, c in enumerate(_slo_cells(r))] for r in slo]
        slo_html = f"<h2>SLO compliance</h2>{_table(SLO_HEAD, rows)}"
    findings_html = "".join(f"<li>{escape(f)}</li>" for f in findings(cmp))
    return (f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>InfraSim comparison report</title><style>{_CSS}</style></head><body>"
            f"<h1>InfraSim comparison report</h1><p class='mut'>Generated {generated} · reference run #{ref.id}</p>"
            f"<h2>Findings</h2><ul>{findings_html}</ul><h2>Runs</h2>{runs}"
            f"<h2>Headline</h2>{_table(['Run', *HEADLINES], head_rows)}<div class='grid'>{charts}</div>"
            f"{slo_html}<h2>Per-service impact</h2>"
            f"{_table(['Service', 'Run', 'Avail.', 'Δ pts', 'Down (min)', 'Δ min', 'Peak ms', 'Lost req', 'Δ lost'], svc_rows)}"
            "</body></html>")


def build_report(repo: Repository, run_ids: list[int], fmt: str = "html", component: str | None = None,
                 metric: str = "response_ms", offline: bool = False) -> tuple[str | bytes, str]:
    """Return (content, media_type); pdf content is bytes. Runs are compared against the first id."""
    if fmt not in FORMATS:
        raise ComparisonError(f"format must be one of {', '.join(FORMATS)}")
    cmp = compare_runs(repo, run_ids)
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if fmt == "md":
        return render_markdown(cmp, generated, slo_table(repo, cmp.runs)), "text/markdown"
    comps = cmp.component_ids()
    component = component if component in comps else next((s for s in cmp.service_ids() if s in comps), comps[0])
    series = metric_overlay(repo, cmp, component, metric)
    if fmt == "pdf":
        from .report_pdf import render_pdf
        rows = [[d.service_id, f"#{d.run_id}", *(f[k] for k in ("avail", "d_avail", "down", "d_down", "peak", "lost", "d_lost"))]
                for d in cmp.services for f in [_fmt(d)]]
        return render_pdf(cmp, generated, series, component, metric, findings(cmp),
                          {r.id: "; ".join(describe_config(r)) for r in cmp.runs}, {r.id: headline(cmp, r) for r in cmp.runs}, rows,
                          [_slo_cells(r) for r in slo_table(repo, cmp.runs)]), "application/pdf"
    overlay = f"<div><h2>{escape(component)} · {escape(metric)}</h2>{cmpfig.overlay_figure(cmp, series, component, metric).to_html(full_html=False, include_plotlyjs=False)}</div>"
    return render_html(cmp, generated, [overlay], offline, slo_table(repo, cmp.runs)), "text/html"
