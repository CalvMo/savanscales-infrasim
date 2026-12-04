from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from infrasim.api.app import create_app
from infrasim.engine.simulation import SimulationEngine
from infrasim.events.log import EventLog
from infrasim.events.models import EventType, Severity
from infrasim.persistence.db import Repository
from infrasim.report import build_report
from infrasim.scenarios.io import export_scenario, import_scenario
from infrasim.scenarios.library import builtin_scenarios, standard_slos
from infrasim.slo.evaluate import evaluate_run
from infrasim.slo.models import SLIKind, SLO
from infrasim.slo.tracker import SLOTracker


def smp(imp=0.0, resp=100.0, err=0.0):
    return NS(impairment=imp, response_ms=resp, error_pct=err)


def test_model_validation():
    with pytest.raises(ValidationError, match="threshold_ms"):
        SLO(id="x", service="s", sli=SLIKind.LATENCY)
    for bad in (0, 100, 120):
        with pytest.raises(ValidationError):
            SLO(id="x", service="s", objective_pct=bad)


def test_good_fraction_per_sli():
    assert SLO(id="a", service="s").good_fraction(smp(imp=0.25)) == 0.75
    lat = SLO(id="l", service="s", sli=SLIKind.LATENCY, threshold_ms=500)
    assert lat.good_fraction(smp(resp=500)) == 1.0 and lat.good_fraction(smp(resp=501)) == 0.0
    assert SLO(id="e", service="s", sli=SLIKind.ERRORS).good_fraction(smp(err=2.5)) == pytest.approx(0.975)


def run_ticks(tr, bad_pattern, tick=60):
    for i, bad in enumerate(bad_pattern):
        tr.observe((i + 1) * tick, {"s": smp(imp=1.0 if bad else 0.0)})


def test_budget_math_whole_run():
    # 99% over a 6000 s run => 60 s budget = one fully bad 60 s tick
    slo = SLO(id="a", service="s", objective_pct=99.0, burn_window_s=120)
    tr = SLOTracker([slo], 60, 6000)
    run_ticks(tr, [0, 1])
    st = tr.status(slo)
    assert st.budget_s == pytest.approx(60) and st.consumed_s == 60 and st.consumed_pct == pytest.approx(100)
    assert st.state == "exhausted" and st.exhausted_at_s == 120 and st.sli_pct == pytest.approx(50)
    assert st.burn_rate == pytest.approx((60 / 120) / 0.01)  # half of the 2-tick burn window was bad


def test_rolling_window_recovers_budget():
    slo = SLO(id="a", service="s", objective_pct=90.0, window_s=600)  # budget 60 s of the last 10 ticks
    tr = SLOTracker([slo], 60, 7200)
    run_ticks(tr, [1] + [0] * 12)
    assert tr.status(slo).consumed_pct == 0  # the bad tick has left the window
    assert tr.series["a"][0][1] == pytest.approx(0) and tr.series["a"][-1][1] == pytest.approx(100)
    assert tr.status(slo).exhausted_at_s == 60  # but exhaustion is remembered


def test_events_fire_once_and_burn_alert_clears():
    log = EventLog()
    slo = SLO(id="a", service="s", objective_pct=99.0, burn_window_s=60, burn_alert=5)
    tr = SLOTracker([slo], 60, 60000, log)  # budget 600 s = 10 bad ticks
    run_ticks(tr, [1] * 6 + [0] * 3)
    msgs = [e.message for e in log.events if e.type is EventType.SLO]
    assert sum("50% of error budget" in m for m in msgs) == 1 and sum("90%" in m for m in msgs) == 0
    assert any("burning" in m for m in msgs) and any("back to" in m for m in msgs)
    run_ticks(tr, [1] * 6)  # continues from index 0 timestamps; fine for counting
    msgs = [(e.severity, e.message) for e in log.events if e.type is EventType.SLO]
    assert sum("exhausted" in m for _, m in msgs) == 1 and any(s is Severity.MAJOR for s, m in msgs if "exhausted" in m)


def test_scenario_validation():
    sc = builtin_scenarios()["baseline"]
    with pytest.raises(ValidationError, match="business service"):
        sc.model_copy(update={}).__class__.model_validate({**sc.model_dump(), "slos": [SLO(id="x", service="db-primary").model_dump()]})
    with pytest.raises(ValidationError, match="duplicate SLO"):
        sc.__class__.model_validate({**sc.model_dump(), "slos": [s.model_dump() for s in standard_slos()[:1] * 2]})


def test_engine_flash_crowd_vs_autoscaled():
    res = {}
    for name in ("flash-crowd-overload", "flash-crowd-autoscaled"):
        e = SimulationEngine(builtin_scenarios()[name]); e.run_to_completion()
        res[name] = ({s.id: s for s in e.slo.statuses()}, [ev for ev in e.log.events if ev.type is EventType.SLO])
    bad, bad_ev = res["flash-crowd-overload"]
    good, good_ev = res["flash-crowd-autoscaled"]
    assert bad["ordering-availability"].state == "exhausted" and bad["ordering-availability"].exhausted_at_s is not None
    assert bad["ordering-latency"].consumed_pct > 100 and any("exhausted" in e.message for e in bad_ev)
    assert all(s.state == "ok" and s.consumed_pct == 0 for s in good.values()) and good_ev == []


def test_slos_are_deterministic_and_replayable():
    repo = Repository("sqlite://")
    e = SimulationEngine(builtin_scenarios()["retry-storm"]); e.run_to_completion()
    rid = repo.save_run(e)
    _, same = repo.replay(rid)
    assert same
    live = {s.id: s.as_dict() for s in e.slo.statuses()}
    stored = {s.id: s.as_dict() for s in evaluate_run(repo, repo.get_run(rid)).statuses()}
    for sid, d in live.items():
        assert stored[sid]["consumed_pct"] == pytest.approx(d["consumed_pct"], rel=1e-3)
        assert stored[sid]["exhausted_at_s"] == d["exhausted_at_s"]


def test_export_import_roundtrip_keeps_slos():
    sc = builtin_scenarios()["flash-crowd-overload"]
    again = import_scenario(export_scenario(sc))
    assert [s.model_dump() for s in again.slos] == [s.model_dump() for s in sc.slos] and len(sc.slos) == 3


@pytest.fixture
def c():
    with TestClient(create_app("sqlite://", "flash-crowd-overload", scheduler=False)) as client:
        client.post("/api/simulation/run")
        client.post("/api/simulation/save")
        yield client


def test_api_live_and_saved(c):
    live = c.get("/api/slos?series=true").json()
    assert {s["id"] for s in live["slos"]} == {"ordering-availability", "ordering-latency", "payments-availability"}
    assert live["series"]["ordering-latency"]["remaining_pct"][-1] < 0
    saved = c.get("/api/runs/1/slos").json()
    assert [s["id"] for s in saved["slos"]] == [s["id"] for s in live["slos"]] and "series" not in saved
    assert saved["slos"][0]["state"] == "exhausted" and c.get("/api/runs/99/slos").status_code == 404


def test_ui_partials(c):
    html = c.get("/ui/slos").text
    assert "ordering-availability" in html and "exhausted" in html
    assert "slochart" in c.get("/ui/slo-chart").text
    c.post("/api/simulation/load", json={"scenario": "baseline"})
    assert "No SLOs" in c.get("/ui/slos").text and "No SLOs" in c.get("/ui/slo-chart").text
    assert "SLOs &amp; error budgets" in c.get("/").text


def test_reports_include_slo_section():
    repo, ids = Repository("sqlite://"), []
    for n in ("flash-crowd-overload", "flash-crowd-autoscaled"):
        e = SimulationEngine(builtin_scenarios()[n]); e.run_to_completion(); ids.append(repo.save_run(e))
    md, _ = build_report(repo, ids, "md")
    assert "## SLO compliance" in md and "ordering-latency" in md and "exhausted" in md and "| ok |" in md
    html, _ = build_report(repo, ids, "html")
    assert "SLO compliance" in html and 'class="bad">exhausted' in html
    pdf, _ = build_report(repo, ids, "pdf")
    assert pdf.startswith(b"%PDF-")
    plain = [Repository("sqlite://")]
    e = SimulationEngine(builtin_scenarios()["baseline"]); e.run_to_completion()
    r2 = plain[0]
    a, b = r2.save_run(e), r2.save_run(e)
    assert "SLO compliance" not in build_report(r2, [a, b], "md")[0]
