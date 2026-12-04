import pytest
from pydantic import ValidationError

from infrasim.domain.impact import propagate, simulate_failure
from infrasim.domain.models import Component, ComponentKind as K, Dependency, HealthStatus as H, TopologyDefinition
from infrasim.domain.topology import Topology, TopologyError


def test_component_defaults_by_kind():
    c = Component(id="x", kind=K.DATABASE)
    assert c.name == "x" and c.baseline.disk_pct > 50


def test_invalid_ids_and_duplicates():
    with pytest.raises(ValidationError):
        Component(id="bad id", kind=K.SERVER)
    with pytest.raises(ValidationError):
        TopologyDefinition(components=[Component(id="a", kind=K.SERVER)] * 2)


def test_unknown_reference_and_cycle_rejected():
    a, b = Component(id="a", kind=K.SERVER), Component(id="b", kind=K.SERVER)
    with pytest.raises(TopologyError):
        Topology(TopologyDefinition(components=[a], dependencies=[Dependency(source="a", target="zz")]))
    with pytest.raises(TopologyError, match="cycle"):
        Topology(TopologyDefinition(components=[a, b], dependencies=[Dependency(source="a", target="b"), Dependency(source="b", target="a")]))
    with pytest.raises(ValidationError):
        Dependency(source="a", target="a")


def test_graph_queries(topo):
    assert topo.dependents_of("disk") == {"db", "app", "svc"}
    assert topo.dependencies_of("svc") == {"app", "web-a", "web-b", "db", "disk", "cache"}
    assert topo.eval_order.index("disk") < topo.eval_order.index("db") < topo.eval_order.index("svc")
    assert topo.depth()["svc"] == 0 and topo.depth()["disk"] == 3


def test_hard_dependency_failure_propagates(topo):
    r = simulate_failure(topo, "disk")
    assert {c: r.status[c] for c in ("disk", "db", "app", "svc")} == {c: H.DOWN for c in ("disk", "db", "app", "svc")}
    assert r.status["web-a"] is H.HEALTHY
    assert r.root_causes["svc"] == {"disk"}


def test_redundancy_absorbs_single_failure_and_shifts_load(topo):
    r = simulate_failure(topo, "web-a")
    assert r.status["app"] is H.DEGRADED and 0 < r.effective["app"] < 0.5
    assert r.status["svc"] is not H.DOWN
    assert r.load_multiplier["web-b"] == pytest.approx(2.0)
    both = propagate(topo, {"web-a": 1, "web-b": 1})
    assert both.status["svc"] is H.DOWN


def test_soft_dependency_degrades_but_never_downs(topo):
    r = simulate_failure(topo, "cache")
    assert r.status["svc"] is H.DEGRADED and r.effective["svc"] < 0.99
    assert r.status["app"] is H.HEALTHY


def test_partial_impairment_flows_downstream(topo):
    r = propagate(topo, {"db": 0.4})
    assert r.effective["app"] == pytest.approx(0.4) and r.effective["svc"] == pytest.approx(0.4)


def test_healthy_when_no_impairment(topo):
    r = propagate(topo, {})
    assert not r.affected() and all(v == 1.0 for v in r.load_multiplier.values())
