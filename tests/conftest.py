import pytest

from infrasim.domain.models import Component, ComponentKind as K, Dependency, TopologyDefinition
from infrasim.domain.topology import Topology
from infrasim.faults.models import FaultSpec, FaultType
from infrasim.scenarios.models import ScenarioDefinition


def mini_def() -> TopologyDefinition:
    """svc -> app -> {web-a, web-b} (redundant, group w);  app -> db -> disk;  svc ~> cache (soft)."""
    c = lambda i, k: Component(id=i, kind=k)
    return TopologyDefinition(
        components=[c("svc", K.BUSINESS_SERVICE), c("app", K.APPLICATION), c("web-a", K.SERVER), c("web-b", K.SERVER),
                    c("db", K.DATABASE), c("disk", K.STORAGE), c("cache", K.SERVER)],
        dependencies=[Dependency(source="svc", target="app"), Dependency(source="app", target="web-a", group="w"),
                      Dependency(source="app", target="web-b", group="w"), Dependency(source="app", target="db"),
                      Dependency(source="db", target="disk"), Dependency(source="svc", target="cache", kind="soft")])


@pytest.fixture
def topo() -> Topology:
    return Topology(mini_def())


@pytest.fixture
def scenario() -> ScenarioDefinition:
    return ScenarioDefinition(name="mini", seed=7, duration_s=3600, tick_s=60, topology=mini_def(),
                              faults=[FaultSpec(id="f1", type=FaultType.OUTAGE, target="db", start_s=600, end_s=1800, recovery_s=300)])
