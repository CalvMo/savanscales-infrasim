import pytest
from sqlalchemy import create_engine, text

from infrasim.domain.capacity import attempts_factor, shed_fraction, solve
from infrasim.domain.models import CapacityPolicy, Component, ComponentKind as K, DemandSurge, RetryPolicy
from infrasim.domain.topology import Topology
from infrasim.engine.simulation import AUTO_PREFIX, SimulationEngine
from infrasim.persistence.db import Repository
from infrasim.scenarios.library import builtin_scenarios, enterprise_topology
from infrasim.scenarios.models import ScenarioDefinition


def test_default_capacity_headroom():
    assert Component(id="s", kind=K.SERVER).baseline.capacity_rps == pytest.approx(400 * 2.5)
    assert Component(id="b", kind=K.BUSINESS_SERVICE).baseline.capacity_rps is None


def test_attempts_and_shed_math():
    assert attempts_factor(0, 3) == 1 and attempts_factor(0.5, 0) == 1
    assert attempts_factor(0.5, 3) == pytest.approx(1.875)
    assert attempts_factor(1.0, 3) == pytest.approx(4.0, rel=0.01)
    assert shed_fraction(0.99) == 0 and shed_fraction(1.0) == 0
    assert 0 < shed_fraction(1.2) < shed_fraction(1.6) < shed_fraction(3.0) <= 0.9
    assert shed_fraction(2.0) > 1 - 1 / 2.0  # collapse: worse than ideal load shedding


def test_surge_factor_shape():
    s = DemandSurge(start_s=100, end_s=200, multiplier=3, ramp_s=50)
    assert s.factor(99) == 1 and s.factor(125) == pytest.approx(2.0) and s.factor(150) == 3 and s.factor(200) == 1
    with pytest.raises(ValueError):
        DemandSurge(start_s=10, end_s=5, multiplier=2)


@pytest.fixture
def tight():
    d = enterprise_topology(db_primary_capacity_rps=1000)
    return Topology(d)


def test_normal_load_has_no_saturation(topo):
    sol = solve(topo, {}, 1.2, 3)
    assert all(u < 0.8 for u in sol.utilization.values()) and not sol.impact.affected()
    assert all(a == 1 for a in sol.retry_factor.values())


def test_overload_sheds_and_flags_impairment(tight):
    sol = solve(tight, {}, 4.0, 0)
    assert sol.utilization["web-1"] > 1 and 0 < sol.impact.effective["web-1"] <= 0.9
    assert sol.impact.status["svc-ordering"].value != "healthy"


def test_retry_storm_is_metastable(tight):
    """Same load, same topology: outcome depends on history, and disabling retries ends the storm."""
    demand = 1.05
    healthy = solve(tight, {}, demand, 3)
    assert healthy.impact.effective["db-primary"] == 0
    storm_state = {c: 0.0 for c in tight.components} | {"db-primary": 0.8}
    shed = {c: 0.0 for c in tight.components} | {"db-primary": 0.8}
    stuck = solve(tight, {}, demand, 3, storm_state, shed)
    assert stuck.impact.effective["db-primary"] > 0.5 and stuck.retry_factor["db-primary"] > 2
    cured = solve(tight, {}, demand, 0, storm_state, shed)
    assert cured.impact.effective["db-primary"] == 0 and cured.retry_factor["db-primary"] == 1


def test_retry_storm_scenario_end_to_end():
    e = SimulationEngine(builtin_scenarios()["retry-storm"])
    e.run_to_completion()
    at = lambda m: next(tk for tk in e.history if tk.ts == m * 60).samples["db-primary"]
    assert at(10).utilization_pct < 100 and at(10).retry_factor == 1
    assert at(20).retry_factor > 2 and at(20).utilization_pct > 150
    # trigger fault is cleared and fully recovered by minute 40, yet the storm is still on
    assert e.faults.instances["trigger"].state.value == "resolved"
    during = at(60)
    assert during.impairment > 0.5 and during.retry_factor > 2 and during.cpu_pct >= 95
    assert at(60).latency_ms > 5 * at(10).latency_ms
    assert any("retry amplification" in ev.message for ev in e.log.events)
    after = at(90)  # breaker disabled retries at 75 min
    assert after.impairment == 0 and after.retry_factor == 1
    assert e.latest().samples["svc-ordering"].impairment == 0


def test_flash_crowd_saturates_then_crashes_and_recovers():
    e = SimulationEngine(builtin_scenarios()["flash-crowd-overload"])
    e.run_to_completion()
    peak = max(e.history, key=lambda t: t.samples["web-1"].utilization_pct).samples["web-1"]
    assert peak.utilization_pct > 100 and peak.cpu_pct >= 95
    crashes = [ev for ev in e.log.events if "crashed under overload" in ev.message]
    assert crashes and any(i.startswith(AUTO_PREFIX) for i in e.faults.instances)
    assert any(tk.samples["svc-ordering"].impairment >= 0.99 for tk in e.history)
    assert e.latest().samples["svc-ordering"].impairment == 0  # surge over, system healthy again


def test_crash_policy_can_be_disabled():
    sc = builtin_scenarios()["flash-crowd-overload"].model_copy(update={"capacity_policy": CapacityPolicy(crash_ratio=None)})
    e = SimulationEngine(sc); e.run_to_completion()
    assert not any(i.startswith(AUTO_PREFIX) for i in e.faults.instances)
    assert max(tk.samples["svc-ordering"].impairment for tk in e.history) < 0.99  # degraded, never down


def test_replay_exact_with_auto_faults_and_retries():
    repo = Repository("sqlite://")
    for name in ("flash-crowd-overload", "retry-storm"):
        e = SimulationEngine(builtin_scenarios()[name]); e.run_to_completion()
        rid = repo.save_run(e)
        assert not any(f["id"].startswith(AUTO_PREFIX) for f in repo.get_run(rid).definition["faults"])
        assert repo.replay(rid)[1] is True, name
        rows = repo.run_metrics(rid, "db-primary")
        assert max(r.utilization_pct for r in rows) > 100


def test_old_database_is_migrated(tmp_path):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    eng = create_engine(url)
    with eng.begin() as c:
        c.execute(text("CREATE TABLE metric_samples (id INTEGER PRIMARY KEY, run_id INTEGER, ts FLOAT, component_id VARCHAR(64), "
                       "cpu_pct FLOAT, memory_pct FLOAT, disk_pct FLOAT, network_mbps FLOAT, latency_ms FLOAT, throughput_rps FLOAT, "
                       "response_ms FLOAT, error_pct FLOAT, impairment FLOAT, status VARCHAR(10))"))
    eng.dispose()
    repo = Repository(url)
    e = SimulationEngine(builtin_scenarios()["baseline"]); e.step(3)
    rid = repo.save_run(e)
    assert repo.run_metrics(rid, "web-1")[0].retry_factor == 1


def test_scenario_validation(scenario):
    data = scenario.model_dump()
    data["fault_generators"] = [{"id": "g", "type": "outage", "targets": ["ghost"], "mtbf_s": 100, "mttr_s": 10}]
    with pytest.raises(ValueError, match="unknown component"):
        ScenarioDefinition.model_validate(data)
    assert RetryPolicy(max_retries=3, disable_at_s=100).retries_at(99) == 3 and RetryPolicy(max_retries=3, disable_at_s=100).retries_at(100) == 0
