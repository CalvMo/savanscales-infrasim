import pytest
from fastapi.testclient import TestClient

from infrasim.api.app import create_app
from infrasim.engine.analysis import service_impacts
from infrasim.engine.simulation import AUTO_PREFIX, SimulationEngine
from infrasim.events.models import EventType
from infrasim.faults.models import FaultSpec
from infrasim.mitigations.models import MitigationSpec, MitigationType as M
from infrasim.persistence.db import Repository
from infrasim.scenarios.io import export_scenario, import_scenario
from infrasim.scenarios.library import builtin_scenarios
from infrasim.scenarios.models import ScenarioDefinition


@pytest.mark.parametrize("kw,msg", [
    (dict(type=M.SCALE_OUT, value=2), "needs a target"),
    (dict(type=M.RESTART), "needs a target"),
    (dict(type=M.SET_RETRIES, value=1.5), "integer"),
    (dict(type=M.SET_RETRIES), "integer"),
    (dict(type=M.SCALE_OUT, target="x", value=0), "capacity factor"),
    (dict(type=M.SHED_LOAD, value=1.5), "admit fraction"),
    (dict(type=M.SHED_LOAD, value=0), "admit fraction"),
])
def test_spec_validation(kw, msg):
    with pytest.raises(ValueError, match=msg):
        MitigationSpec(id="m", **kw)


def test_describe():
    assert "circuit breaker" in MitigationSpec(id="m", type=M.SET_RETRIES, value=0).describe()
    assert "x2" in MitigationSpec(id="m", type=M.SCALE_OUT, target="db", value=2, delay_s=60).describe()


def storm_engine(until_min=45):
    e = SimulationEngine(builtin_scenarios()["retry-storm"].model_copy(update={"retry_policy": builtin_scenarios()["retry-storm"].retry_policy.model_copy(update={"disable_at_s": None})}))
    e.step(until_min)
    return e


def db(e):
    return e.latest().samples["db-primary"]


def test_live_circuit_breaker_ends_storm_and_is_recorded():
    e = storm_engine()
    assert db(e).retry_factor > 2 and db(e).utilization_pct > 150
    e.apply_mitigation(MitigationSpec(id="breaker", type=M.SET_RETRIES, value=0))
    e.step(3)
    assert db(e).retry_factor == 1 and db(e).impairment == 0 and db(e).utilization_pct < 100
    ev = next(x for x in e.log.events if x.type is EventType.MITIGATION_APPLIED)
    assert "circuit breaker" in ev.message
    e.run_to_completion()
    assert e.latest().samples["svc-ordering"].impairment == 0


def test_scale_out_ramps_capacity_linearly():
    e = storm_engine()
    before = db(e).utilization_pct
    e.apply_mitigation(MitigationSpec(id="s", type=M.SCALE_OUT, target="db-primary", value=2.2, delay_s=600))
    e.step(5)  # half way: scale ~1.6
    mid = e.mitigations.capacity_scale(e.now)["db-primary"]
    assert 1.5 < mid < 1.7
    e.step(10)
    assert e.mitigations.capacity_scale(e.now)["db-primary"] == pytest.approx(2.2)
    assert db(e).utilization_pct < before / 2 and db(e).impairment == 0  # storm over


def test_shed_load_reduces_offered_load_and_counts_as_lost_requests():
    e = SimulationEngine(builtin_scenarios()["baseline"])
    e.step(10)
    before = e.latest().samples["web-1"]
    e.apply_mitigation(MitigationSpec(id="shed", type=M.SHED_LOAD, value=0.5))
    e.step(5)
    after = e.latest().samples["web-1"]
    assert after.throughput_rps == pytest.approx(before.throughput_rps * 0.5, rel=0.2)
    assert e.mitigations.admit == 0.5
    impact = {i.service_id: i for i in service_impacts(e)}["svc-ordering"]
    assert impact.lost_requests > 0  # shed traffic is visible as lost demand


def test_restart_clears_leak_but_not_a_retry_storm():
    sc = builtin_scenarios()["web-tier-memory-leak"]
    e = SimulationEngine(sc)
    e.step(35)  # leak well advanced, fault still active (ends at 60 min)
    assert e.latest().samples["web-1"].memory_pct > 60
    e.apply_mitigation(MitigationSpec(id="r", type=M.RESTART, target="web-1"))
    e.step(1)
    assert e.latest().samples["web-1"].status.value == "down"           # restarting (60 s down-time)
    e.step(1)
    assert e.latest().samples["web-1"].status.value == "degraded"       # warming up
    assert e.faults.instances["f1"].state.value in ("recovering", "resolved")
    e.step(12)
    assert e.latest().samples["web-1"].memory_pct < 70 and e.latest().samples["web-1"].impairment == 0
    assert any(i.startswith(AUTO_PREFIX + "restart-") for i in e.faults.instances)
    storm = storm_engine()
    storm.apply_mitigation(MitigationSpec(id="r", type=M.RESTART, target="db-primary"))
    storm.step(12)
    assert db(storm).retry_factor > 2  # restart alone does not break the feedback loop


def test_replay_is_exact_with_live_mitigations():
    repo = Repository("sqlite://")
    e = storm_engine()
    e.apply_mitigation(MitigationSpec(id="a", type=M.SHED_LOAD, value=0.8))
    e.step(4)
    e.apply_mitigation(MitigationSpec(id="b", type=M.SCALE_OUT, target="db-primary", value=2, delay_s=300))
    e.step(3)
    e.apply_mitigation(MitigationSpec(id="c", type=M.RESTART, target="web-2"))
    e.step(3)
    e.apply_mitigation(MitigationSpec(id="d", type=M.SET_RETRIES, value=0))
    e.step(20)
    rid = repo.save_run(e)
    snap = ScenarioDefinition.model_validate(repo.get_run(rid).definition)
    assert [m.id for m in snap.mitigations] == ["a", "b", "c", "d"]
    assert not any(f.id.startswith(AUTO_PREFIX) for f in snap.faults)
    assert repo.replay(rid)[1] is True


def test_scenario_mitigations_validate_and_roundtrip():
    sc = builtin_scenarios()["retry-storm-mitigated"]
    assert import_scenario(export_scenario(sc)) == sc
    data = sc.model_dump()
    data["mitigations"][0]["target"] = "ghost"
    with pytest.raises(ValueError, match="unknown component"):
        ScenarioDefinition.model_validate(data)
    data = sc.model_dump()
    data["mitigations"].append(data["mitigations"][0])
    with pytest.raises(ValueError, match="duplicate mitigation"):
        ScenarioDefinition.model_validate(data)


def test_mitigated_scenario_beats_unmitigated():
    out = {}
    for name in ("retry-storm", "retry-storm-mitigated"):
        e = SimulationEngine(builtin_scenarios()[name]); e.run_to_completion()
        out[name] = {i.service_id: i for i in service_impacts(e)}["svc-ordering"]
    assert out["retry-storm-mitigated"].lost_requests < 0.7 * out["retry-storm"].lost_requests
    assert out["retry-storm-mitigated"].degraded_s < out["retry-storm"].degraded_s


@pytest.fixture
def c():
    with TestClient(create_app("sqlite://", "baseline")) as client:
        yield client


def test_api_mitigations(c):
    c.post("/api/simulation/step?n=5")
    r = c.post("/api/mitigations", json={"type": "shed_load", "value": 0.7})
    assert r.status_code == 201 and r.json()["id"] == "mit-1" and "70%" in r.json()["description"]
    c.post("/api/simulation/step?n=2")
    st = c.get("/api/simulation").json()
    assert st["admit_fraction"] == 0.7 and st["mitigations"] == 1
    assert c.get("/api/mitigations").json()[0]["state"] == "applied"
    assert c.post("/api/mitigations", json={"type": "set_retries", "value": 9.5}).status_code == 422
    assert c.post("/api/mitigations", json={"type": "restart", "target": "ghost"}).status_code == 404
    assert c.post("/api/mitigations", json={"id": "mit-1", "type": "set_retries", "value": 0}).status_code == 409
    c.post("/api/simulation/step?n=2")
    assert c.post("/api/mitigations", json={"type": "set_retries", "value": 0}).json()["id"] == "mit-2"
    c.post("/api/simulation/run")
    rid = c.post("/api/simulation/save").json()["run_id"]
    assert c.post(f"/api/runs/{rid}/replay").json()["identical"] is True


def test_ui_mitigate(c):
    c.post("/api/simulation/step?n=3")
    ok = c.post("/ui/action/mitigate", data={"type": "scale_out", "target": "web-1", "value": "2", "delay_s": "120"})
    assert ok.status_code == 200 and "mit-1" in ok.text and "sev-3" not in ok.text
    bad = c.post("/ui/action/mitigate", data={"type": "scale_out", "target": "", "value": "2"})
    assert "needs a target" in bad.text
    assert "unknown component" in c.post("/ui/action/mitigate", data={"type": "restart", "target": "nope"}).text
