import pytest
from fastapi.testclient import TestClient

from infrasim.api.app import create_app
from infrasim.autoscaling.models import AutoscalePolicy
from infrasim.domain.models import ComponentKind as K, DemandSurge
from infrasim.engine.analysis import service_impacts
from infrasim.engine.simulation import SimulationEngine
from infrasim.events.models import EventType
from infrasim.mitigations.models import AUTO_PREFIX, MitigationSpec, MitigationType as M
from infrasim.persistence.db import Repository
from infrasim.scenarios.io import export_scenario, import_scenario
from infrasim.scenarios.library import builtin_scenarios
from infrasim.scenarios.models import ScenarioDefinition


@pytest.mark.parametrize("kw,msg", [
    (dict(), "targets or kinds"),
    (dict(kinds=[K.BUSINESS_SERVICE]), "no capacity"),
    (dict(kinds=[K.SERVER], metric="bogus"), "metric must be"),
    (dict(kinds=[K.SERVER], scale_in_below=90, scale_out_above=80), "hysteresis"),
    (dict(kinds=[K.SERVER], min_scale=5, max_scale=2), "min_scale"),
])
def test_policy_validation(kw, msg):
    with pytest.raises(ValueError, match=msg):
        AutoscalePolicy(id="p", **kw)


def surge_scenario(scenario, **policy):
    base = dict(id="p", targets=["web-a"], scale_out_above=70, scale_in_below=30, out_for_s=60, step=1, max_scale=3,
                provision_s=120, cooldown_s=120, in_for_s=600)
    return scenario.model_copy(update={
        "faults": [], "duration_s": 7200, "demand_surges": [DemandSurge(start_s=600, end_s=2400, multiplier=4, ramp_s=300)],
        "autoscaling": [AutoscalePolicy(**(base | policy))]})


def test_scale_out_with_lag_cooldown_and_cap(scenario):
    e = SimulationEngine(surge_scenario(scenario))
    e.run_to_completion()
    scales = [(tk.ts, tk.samples["web-a"].capacity_scale) for tk in e.history]
    outs = [ev for ev in e.log.events if ev.type is EventType.AUTOSCALE and "scaling out" in ev.message]
    assert len(outs) == 2 and max(v for _, v in scales) == 3  # +1 each, capped at max_scale 3
    t1, t2 = outs[0].ts, outs[1].ts
    assert t2 - t1 >= 120                                      # cooldown respected
    at = dict(scales)
    assert at[t1] == 1 and at[t1 + 60] == pytest.approx(1.5, abs=1e-3) and at[t1 + 120] == pytest.approx(2, abs=1e-3)  # provisioning lag, linear ramp
    assert max(tk.samples["web-a"].utilization_pct for tk in e.history) > 70


def test_scale_in_after_demand_drops_never_below_min(scenario):
    e = SimulationEngine(surge_scenario(scenario))
    e.run_to_completion()
    assert e.latest().samples["web-a"].capacity_scale == 1.0
    ins = [ev for ev in e.log.events if "scaling in" in ev.message]
    assert ins and min(tk.samples["web-a"].capacity_scale for tk in e.history) >= 1.0
    assert all(ev.ts > 2400 for ev in ins)                     # only after the surge
    summary = {s["target"]: s for s in e.autoscaler.summary()}["web-a"]
    assert summary["scale_outs"] == 2 and summary["scale_ins"] == 2


def test_no_flapping_in_steady_state(scenario):
    sc = scenario.model_copy(update={"faults": [], "autoscaling": [AutoscalePolicy(id="p", kinds=[K.SERVER], out_for_s=60)]})
    e = SimulationEngine(sc); e.run_to_completion()
    assert not any(ev.type is EventType.AUTOSCALE for ev in e.log.events)


def test_kinds_selection_and_metric_choice(scenario):
    sc = surge_scenario(scenario, targets=[], kinds=[K.SERVER], metric="cpu_pct", scale_out_above=60)
    e = SimulationEngine(sc); e.run_to_completion()
    scaled = {ev.source for ev in e.log.events if ev.type is EventType.AUTOSCALE}
    assert scaled <= {"web-a", "web-b", "cache"} and "web-a" in scaled


def test_autoscaling_outperforms_fixed_capacity():
    sc = builtin_scenarios()
    res = {}
    for name in ("flash-crowd-overload", "flash-crowd-autoscaled"):
        e = SimulationEngine(sc[name]); e.run_to_completion()
        res[name] = {i.service_id: i for i in service_impacts(e)}["svc-ordering"]
    a, b = res["flash-crowd-overload"], res["flash-crowd-autoscaled"]
    assert b.downtime_s == 0 < a.downtime_s
    assert b.lost_requests < 0.5 * a.lost_requests and b.availability_pct > a.availability_pct + 10


def test_manual_scale_and_autoscaler_coexist_and_replay_exactly(scenario):
    repo = Repository("sqlite://")
    e = SimulationEngine(surge_scenario(scenario))
    e.step(12)
    e.apply_mitigation(MitigationSpec(id="manual", type=M.SCALE_OUT, target="web-a", value=2, delay_s=60))
    e.run_to_completion()
    rid = repo.save_run(e)
    snap = ScenarioDefinition.model_validate(repo.get_run(rid).definition)
    assert [m.id for m in snap.mitigations] == ["manual"]            # generated actions are not stored
    assert len(snap.autoscaling) == 1
    assert any(i.startswith(AUTO_PREFIX + "scale-") for i in e.mitigations.instances)
    assert repo.replay(rid)[1] is True
    assert max(r.capacity_scale for r in repo.run_metrics(rid, "web-a")) >= 2


def test_export_import_roundtrip():
    sc = builtin_scenarios()["flash-crowd-autoscaled"]
    assert import_scenario(export_scenario(sc)) == sc
    data = sc.model_dump()
    data["autoscaling"][0]["targets"] = ["ghost"]
    with pytest.raises(ValueError, match="unknown component"):
        ScenarioDefinition.model_validate(data)


def test_api_and_dashboard():
    with TestClient(create_app("sqlite://", "flash-crowd-autoscaled")) as c:
        c.post("/api/simulation/step?n=30")
        body = c.get("/api/autoscaling").json()
        assert body["policies"][0]["id"] == "tier" and body["targets"] and max(body["capacity_scale"].values()) >= 2
        status = c.get("/ui/status").text
        assert "capacity factor" in status
        assert any(ev["type"] == "autoscale" for ev in c.get("/api/events").json())
        assert "capacity_scale" in c.get("/api/components/web-1/metrics").json()[-1]
