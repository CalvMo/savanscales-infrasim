import json

import pytest

from infrasim.domain.models import ComponentKind as K
from infrasim.engine.simulation import SimulationEngine
from infrasim.faults.generator import expand_generators
from infrasim.faults.models import FaultGenerator, FaultType
from infrasim.persistence.db import Repository
from infrasim.scenarios.io import export_scenario, import_scenario
from infrasim.scenarios.library import builtin_scenarios


def gen(**kw):
    base = dict(id="g", type=FaultType.OUTAGE, kinds=[K.SERVER], mtbf_s=3000, mttr_s=600)
    return FaultGenerator(**(base | kw))


def test_generator_validation():
    with pytest.raises(ValueError, match="targets or kinds"):
        FaultGenerator(id="g", type="outage", mtbf_s=1, mttr_s=1)
    with pytest.raises(ValueError, match="business"):
        gen(kinds=[K.BUSINESS_SERVICE])
    with pytest.raises(ValueError):
        gen(mtbf_s=0)


def test_expansion_deterministic_and_seed_sensitive(topo):
    a = expand_generators([gen()], topo, 1, 36000)
    assert a == expand_generators([gen()], topo, 1, 36000)
    assert a != expand_generators([gen()], topo, 2, 36000)
    assert a


def test_expansion_properties(topo):
    specs = expand_generators([gen(kinds=[], targets=["web-a", "db"], recovery_s=120)], topo, 5, 100_000)
    assert {s.target for s in specs} == {"web-a", "db"}
    assert len({s.id for s in specs}) == len(specs)
    for s in specs:
        assert 0 <= s.start_s < 100_000 and s.end_s - s.start_s >= 60
    for target in ("web-a", "db"):
        mine = sorted((s for s in specs if s.target == target), key=lambda s: s.start_s)
        for a, b in zip(mine, mine[1:]):  # never overlap, incl. recovery warm-up
            assert b.start_s >= a.end_s + 120 - 0.1


def test_failure_rate_matches_mtbf(topo):
    mtbf, mttr, rec = 2000, 500, 300
    n = len(expand_generators([gen(kinds=[], targets=["web-a"], mtbf_s=mtbf, mttr_s=mttr, min_repair_s=1, recovery_s=rec)],
                              topo, 3, 4_000_000))
    expected = 4_000_000 / (mtbf + mttr + rec)
    assert expected * 0.85 < n < expected * 1.15


def test_kinds_expansion_picks_matching_components(topo):
    targets = {s.target for s in expand_generators([gen(kinds=[K.SERVER], mtbf_s=500)], topo, 1, 50_000)}
    assert targets <= {"web-a", "web-b", "cache"} and len(targets) == 3


def test_builtin_random_failures_is_reproducible_and_replayable():
    sc = builtin_scenarios()["random-failures"]
    a, b = SimulationEngine(sc), SimulationEngine(sc)
    a.run_to_completion(); b.run_to_completion()
    assert [t.samples for t in a.history] == [t.samples for t in b.history]
    gen_faults = [i for i in a.faults.instances if i.startswith("gen-")]
    assert len(gen_faults) >= 10
    assert any(ev.message.startswith("Fault gen-") for ev in a.log.events)
    c = SimulationEngine(sc, seed=8); c.run_to_completion()
    assert {i for i in c.faults.instances} != {i for i in a.faults.instances} or [t.samples for t in c.history] != [t.samples for t in a.history]
    repo = Repository("sqlite://")
    rid = repo.save_run(a)
    snap = repo.get_run(rid).definition
    assert snap["fault_generators"] == [] and len(snap["faults"]) == len(a.faults.instances)  # concrete faults stored
    assert repo.replay(rid)[1] is True


def test_export_import_preserves_generators_and_behaviour():
    sc = builtin_scenarios()["random-failures"]
    back = import_scenario(export_scenario(sc))
    assert back == sc and json.loads(export_scenario(sc))["scenario"]["fault_generators"][0]["id"] == "server-crash"
    a, b = SimulationEngine(sc), SimulationEngine(back)
    a.step(100); b.step(100)
    assert [t.samples for t in a.history] == [t.samples for t in b.history]
