import pytest

from infrasim.engine.simulation import SimulationEngine
from infrasim.faults.models import FaultSpec
from infrasim.persistence.db import Repository
from infrasim.scenarios.library import builtin_scenarios, enterprise_topology
from infrasim.scenarios.models import ScenarioDefinition
from infrasim.domain.topology import Topology


@pytest.fixture
def repo():
    return Repository("sqlite://")


def test_scenario_crud_roundtrip(repo, scenario):
    repo.save_scenario(scenario)
    assert repo.get_scenario("mini") == scenario
    repo.save_scenario(scenario.model_copy(update={"description": "v2"}))
    assert len(repo.list_scenarios()) == 1 and repo.get_scenario("mini").description == "v2"
    assert repo.delete_scenario("mini") and not repo.delete_scenario("mini") and repo.get_scenario("mini") is None


def test_scenario_rejects_unknown_fault_target(scenario):
    data = scenario.model_dump()
    data["faults"] = [FaultSpec(id="x", type="outage", target="ghost").model_dump()]
    with pytest.raises(ValueError, match="unknown component"):
        ScenarioDefinition.model_validate(data)


def test_run_persistence_and_exact_replay(repo, scenario):
    e = SimulationEngine(scenario)
    e.run_to_completion()
    rid = repo.save_run(e)
    run = repo.get_run(rid)
    assert run.status == "completed" and run.summary and run.seed == 7
    series = repo.run_metrics(rid, "svc")
    assert len(series) == len(e.history) and series[0].ts == 0
    assert [x.message for x in repo.run_events(rid)] == [x.message for x in e.log.events]
    replayed, identical = repo.replay(rid)
    assert identical and [t.samples for t in replayed.history] == [t.samples for t in e.history]
    assert repo.delete_run(rid) and repo.get_run(rid) is None and repo.run_metrics(rid, "svc") == []


def test_replay_includes_manual_interventions(repo, scenario):
    e = SimulationEngine(scenario.model_copy(update={"faults": []}))
    e.step(8)
    e.inject_fault(FaultSpec(id="m", type="degradation", target="web-a", severity=0.6))
    e.step(8)
    e.recover_fault("m")
    e.step(12)
    rid = repo.save_run(e)
    assert repo.replay(rid)[1] is True


def test_builtin_scenarios_valid_and_distinct():
    scs = builtin_scenarios()
    assert len(scs) >= 7
    Topology(enterprise_topology())
    for name, sc in scs.items():
        e = SimulationEngine(sc)
        e.run_to_completion()
        assert e.status.value == "completed", name
    base = SimulationEngine(scs["baseline"]); base.run_to_completion()
    assert all(tk.samples["svc-ordering"].impairment == 0 for tk in base.history)


@pytest.mark.parametrize("name,expect_down", [("db-primary-outage", True), ("core-switch-failure", False), ("storage-exhaustion-cascade", True),
                                              ("web-tier-memory-leak", False)])
def test_builtin_incident_outcomes(name, expect_down):
    e = SimulationEngine(builtin_scenarios()[name]); e.run_to_completion()
    went_down = any(tk.samples["svc-ordering"].impairment >= 0.99 for tk in e.history)
    assert went_down is expect_down
    assert e.latest().samples["svc-ordering"].impairment < 0.05  # everything recovers by end
