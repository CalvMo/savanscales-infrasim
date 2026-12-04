"""Reference enterprise topology and built-in failure scenarios."""
from __future__ import annotations

from ..autoscaling.models import AutoscalePolicy
from ..domain.models import (CapacityPolicy, Component, ComponentKind as K, DemandSurge, Dependency, DependencyKind,
                             RetryPolicy, TopologyDefinition)
from ..faults.models import FaultGenerator, FaultSpec, FaultType
from ..mitigations.models import MitigationSpec, MitigationType
from ..slo.models import SLO, SLIKind
from .models import ScenarioDefinition


def _c(id: str, kind: K, name: str = "", **baseline) -> Component:
    from ..domain.models import KIND_BASELINES
    b = KIND_BASELINES[kind].model_copy(update=baseline) if baseline else None
    return Component(id=id, kind=kind, name=name or id, baseline=b)


def enterprise_topology(db_primary_capacity_rps: float | None = None) -> TopologyDefinition:
    comps = [
        _c("svc-ordering", K.BUSINESS_SERVICE, "Online Ordering"),
        _c("svc-payments", K.BUSINESS_SERVICE, "Payment Processing"),
        _c("svc-support", K.BUSINESS_SERVICE, "Customer Support"),
        _c("app-portal", K.APPLICATION, "Web Portal"),
        _c("app-orders", K.APPLICATION, "Order API"),
        _c("app-payments", K.APPLICATION, "Payments API"),
        _c("app-auth", K.APPLICATION, "Auth Service"),
        _c("app-crm", K.APPLICATION, "CRM"),
        _c("app-recs", K.APPLICATION, "Recommendations"),
        _c("web-1", K.SERVER), _c("web-2", K.SERVER), _c("web-3", K.SERVER),
        _c("api-1", K.SERVER), _c("api-2", K.SERVER),
        _c("db-primary", K.DATABASE, "Orders DB (primary)",
           **({"capacity_rps": db_primary_capacity_rps} if db_primary_capacity_rps else {})),
        _c("db-replica", K.DATABASE, "Orders DB (replica)"),
        _c("san-1", K.STORAGE, "SAN Array"),
        _c("lb-1", K.NETWORK_DEVICE, "Load Balancer"),
        _c("fw-1", K.NETWORK_DEVICE, "Firewall"),
        _c("sw-core-1", K.NETWORK_DEVICE, "Core Switch A"),
        _c("sw-core-2", K.NETWORK_DEVICE, "Core Switch B"),
    ]
    D = Dependency
    soft = DependencyKind.SOFT
    deps = [
        D(source="svc-ordering", target="app-portal"), D(source="svc-ordering", target="app-orders"),
        D(source="svc-ordering", target="app-recs", kind=soft),
        D(source="svc-payments", target="app-payments"), D(source="svc-payments", target="app-auth"),
        D(source="svc-support", target="app-crm"), D(source="svc-support", target="app-auth"),
        D(source="app-portal", target="lb-1"), D(source="app-portal", target="app-auth"),
        *[D(source="app-portal", target=w, group="web") for w in ("web-1", "web-2", "web-3")],
        *[D(source="app-orders", target=a, group="api") for a in ("api-1", "api-2")],
        D(source="app-orders", target="db-primary"),
        D(source="app-payments", target="db-primary"), D(source="app-payments", target="api-1", group="api"),
        D(source="app-payments", target="api-2", group="api"),
        D(source="app-auth", target="db-primary", group="db"), D(source="app-auth", target="db-replica", group="db"),
        D(source="app-crm", target="db-replica"), D(source="app-crm", target="api-2"),
        D(source="app-recs", target="db-replica"),
        D(source="db-primary", target="san-1"), D(source="db-replica", target="san-1"),
        D(source="lb-1", target="fw-1"),
        *[D(source="fw-1", target=s, group="core") for s in ("sw-core-1", "sw-core-2")],
        *[D(source=h, target=s, group="core") for h in ("web-1", "web-2", "web-3", "api-1", "api-2", "db-primary", "db-replica", "san-1")
          for s in ("sw-core-1", "sw-core-2")],
    ]
    return TopologyDefinition(components=comps, dependencies=deps)


def _scenario(name: str, description: str, faults: list[FaultSpec], seed: int = 42, duration_s: float = 7200,
              topology: TopologyDefinition | None = None, **extra) -> ScenarioDefinition:
    return ScenarioDefinition(name=name, description=description, seed=seed, duration_s=duration_s,
                              topology=topology or enterprise_topology(), faults=faults, **extra)


F, T = FaultSpec, FaultType


def standard_slos() -> list[SLO]:
    """Typical targets for the enterprise estate: ordering availability + latency, payments availability."""
    return [SLO(id="ordering-availability", service="svc-ordering", objective_pct=99.0),
            SLO(id="ordering-latency", service="svc-ordering", sli=SLIKind.LATENCY, objective_pct=95.0, threshold_ms=1000),
            SLO(id="payments-availability", service="svc-payments", objective_pct=99.5)]


def builtin_scenarios() -> dict[str, ScenarioDefinition]:
    s = [
        _scenario("baseline", "No faults: normal diurnal operation of the enterprise estate.", [], duration_s=3600),
        _scenario("db-primary-outage",
                  "Primary database crashes at 15 min; restored at 45 min. Dependent APIs and services fail, then recover.",
                  [F(id="f1", type=T.OUTAGE, target="db-primary", start_s=900, end_s=2700, recovery_s=600)]),
        _scenario("core-switch-failure",
                  "One of two redundant core switches fails: services stay up but run hot on the survivor.",
                  [F(id="f1", type=T.OUTAGE, target="sw-core-1", start_s=900, end_s=3600, recovery_s=300)]),
        _scenario("web-tier-memory-leak",
                  "Memory leak on web-1 grows over 40 minutes until OOM; a restart at 60 min recovers it.",
                  [F(id="f1", type=T.MEMORY_EXHAUSTION, target="web-1", start_s=600, end_s=3600, ramp_s=2400, recovery_s=300)]),
        _scenario("storage-exhaustion-cascade",
                  "SAN fills up, databases lose storage and take payments and ordering down with them.",
                  [F(id="f1", type=T.DISK_EXHAUSTION, target="san-1", start_s=600, end_s=4200, ramp_s=1800, recovery_s=900)],
                  duration_s=7200),
        _scenario("network-degradation",
                  "Latency spike on the firewall followed by packet loss on the load balancer.",
                  [F(id="f1", type=T.LATENCY_SPIKE, target="fw-1", start_s=600, end_s=2400, ramp_s=300, extra_latency_ms=400),
                   F(id="f2", type=T.PACKET_LOSS, target="lb-1", start_s=1800, end_s=3600, ramp_s=300, severity=0.6)]),
        _scenario("compound-incident",
                  "CPU exhaustion on api-1 plus loss of web-2, then a replica outage: layered failures and staged recovery.",
                  [F(id="f1", type=T.CPU_EXHAUSTION, target="api-1", start_s=600, end_s=3000, ramp_s=300, recovery_s=300),
                   F(id="f2", type=T.OUTAGE, target="web-2", start_s=1200, end_s=3300),
                   F(id="f3", type=T.OUTAGE, target="db-replica", start_s=1800, end_s=3900, recovery_s=600)]),
        _scenario("flash-crowd-overload",
                  "Traffic triples (x3.5) with no autoscaling: tiers saturate, the database crashes under overload, "
                  "restarts into the same load and crash-loops until the surge ends.",
                  [], demand_surges=[DemandSurge(start_s=1200, end_s=3600, multiplier=3.5, ramp_s=600)], slos=standard_slos()),
        _scenario("flash-crowd-autoscaled",
                  "The flash-crowd traffic surge, but every tier autoscales: a replica is added when load stays above 75 % "
                  "(2 min provisioning lag, 2 min cooldown) and removed again after the surge. "
                  "Compare against `flash-crowd-overload`.",
                  [], demand_surges=[DemandSurge(start_s=1200, end_s=3600, multiplier=3.5, ramp_s=600)], slos=standard_slos(),
                  autoscaling=[AutoscalePolicy(id="tier", kinds=[K.SERVER, K.APPLICATION, K.DATABASE, K.NETWORK_DEVICE, K.STORAGE], scale_out_above=75,
                                               scale_in_below=35, out_for_s=60, step=1, max_scale=6, provision_s=120,
                                               cooldown_s=120, in_for_s=900)]),
        _scenario("retry-storm",
                  "A 20-minute database degradation triggers client retries (x3) that keep the database saturated long "
                  "after the fault is gone (metastable failure) until a circuit breaker disables retries at 75 min.",
                  [F(id="trigger", type=T.DEGRADATION, target="db-primary", start_s=900, end_s=2100, severity=0.8, recovery_s=300)],
                  topology=enterprise_topology(db_primary_capacity_rps=1000),
                  retry_policy=RetryPolicy(max_retries=3, disable_at_s=4500), capacity_policy=CapacityPolicy(crash_ratio=None),
                  slos=standard_slos()),
        _scenario("retry-storm-mitigated",
                  "The retry-storm incident, but operators react: at 45 min the database is scaled out x2.2 (5 min to "
                  "provision), which ends the storm far earlier. Compare against `retry-storm`.",
                  [F(id="trigger", type=T.DEGRADATION, target="db-primary", start_s=900, end_s=2100, severity=0.8, recovery_s=300)],
                  topology=enterprise_topology(db_primary_capacity_rps=1000),
                  retry_policy=RetryPolicy(max_retries=3), capacity_policy=CapacityPolicy(crash_ratio=None), slos=standard_slos(),
                  mitigations=[MitigationSpec(id="scale-db", type=MitigationType.SCALE_OUT, at_s=2700, target="db-primary",
                                              value=2.2, delay_s=300)]),
        _scenario("random-failures",
                  "Four hours of stochastic failures: servers crash (MTBF 2 h, MTTR 15 min), network devices drop packets "
                  "and applications hit CPU exhaustion, all drawn from the seed.",
                  [], seed=7, duration_s=14400,
                  fault_generators=[
                      FaultGenerator(id="server-crash", type=T.OUTAGE, kinds=[K.SERVER], mtbf_s=7200, mttr_s=900),
                      FaultGenerator(id="net-loss", type=T.PACKET_LOSS, kinds=[K.NETWORK_DEVICE], mtbf_s=9000, mttr_s=600,
                                     severity=0.5, ramp_s=120),
                      FaultGenerator(id="app-cpu", type=T.CPU_EXHAUSTION, kinds=[K.APPLICATION], mtbf_s=10800, mttr_s=900,
                                     severity=0.8, ramp_s=300)]),
    ]
    return {sc.name: sc for sc in s}
