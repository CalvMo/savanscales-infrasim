import pytest

from infrasim.domain.topology import TopologyError

from infrasim.domain.models import HealthStatus as H
from infrasim.engine.analysis import service_impacts
from infrasim.engine.runner import SimulationRunner
from infrasim.engine.simulation import SimStatus, SimulationEngine
from infrasim.events.models import EventType, Severity
from infrasim.faults.manager import FaultState
from infrasim.faults.models import FaultSpec


def test_step_advances_clock_and_records(scenario):
    e = SimulationEngine(scenario)
    assert e.now == 0 and len(e.history) == 1 and e.status is SimStatus.IDLE
    e.step(5)
    assert e.now == 300 and len(e.history) == 6 and e.status is SimStatus.PAUSED


def test_completes_and_stops(scenario):
    e = SimulationEngine(scenario)
    e.run_to_completion()
    assert e.status is SimStatus.COMPLETED and e.now == 3600
    assert e.step(5) == 0
    assert e.log.events[-1].type is EventType.SIM_COMPLETED


def test_fault_lifecycle_and_service_impact(scenario):
    e = SimulationEngine(scenario)
    e.run_to_completion()
    status = {tk.ts: tk.samples["svc"].status for tk in e.history}
    assert status[540] is H.HEALTHY and status[600 + 60] is H.DOWN and status[1800 + 60] is not H.DOWN
    assert status[3600] is H.HEALTHY                       # recovery completes
    inst = e.faults.instances["f1"]
    assert inst.state is FaultState.RESOLVED and inst.started_at == 600 and inst.cleared_at == 1800
    imp = {i.service_id: i for i in service_impacts(e)}["svc"]
    assert imp.root_causes == ["db"] and 1100 <= imp.downtime_s <= 1300 and imp.availability_pct < 100 and imp.lost_requests > 0


def test_events_cover_incident_with_root_cause(scenario):
    e = SimulationEngine(scenario)
    e.run_to_completion()
    types = [ev.type for ev in e.log.events]
    for t in (EventType.FAULT_INJECTED, EventType.FAULT_CLEARED, EventType.RECOVERY_COMPLETED, EventType.SERVICE_IMPACT, EventType.SERVICE_RESTORED):
        assert t in types
    down = next(ev for ev in e.log.events if ev.source == "svc" and "DOWN" in ev.message)
    assert down.severity is Severity.CRITICAL and "db" in down.message and "db" in down.components
    assert [ev.seq for ev in e.log.events] == list(range(1, len(e.log.events) + 1))
    assert all(a.ts <= b.ts for a, b in zip(e.log.events, e.log.events[1:]))
    assert e.log.query(Severity.CRITICAL) and all(ev.severity >= Severity.CRITICAL for ev in e.log.query(Severity.CRITICAL))


def test_threshold_events(scenario):
    sc = scenario.model_copy(update={"faults": [FaultSpec(id="c", type="cpu_exhaustion", target="web-a", start_s=300, end_s=1200, ramp_s=120)]})
    e = SimulationEngine(sc)
    e.run_to_completion()
    msgs = [ev.message for ev in e.log.events if ev.type is EventType.THRESHOLD_BREACH]
    assert any("CPU on web-a" in m for m in msgs)
    assert any(ev.type is EventType.THRESHOLD_CLEARED for ev in e.log.events)


def test_determinism_and_reset(scenario):
    a, b = SimulationEngine(scenario), SimulationEngine(scenario)
    a.run_to_completion(); b.run_to_completion()
    assert [t.samples for t in a.history] == [t.samples for t in b.history]
    assert [e.message for e in a.log.events] == [e.message for e in b.log.events]
    a.reset()
    assert a.now == 0 and len(a.history) == 1 and a.status is SimStatus.IDLE
    a.run_to_completion()
    assert [t.samples for t in a.history] == [t.samples for t in b.history]
    c = SimulationEngine(scenario, seed=99); c.run_to_completion()
    assert [t.samples for t in c.history] != [t.samples for t in b.history]


def test_step_granularity_does_not_change_results(scenario):
    a, b = SimulationEngine(scenario), SimulationEngine(scenario)
    a.step(60)
    for _ in range(60):
        b.step(1)
    assert [t.samples for t in a.history] == [t.samples for t in b.history]


def test_manual_injection_and_recovery(scenario):
    sc = scenario.model_copy(update={"faults": []})
    e = SimulationEngine(sc)
    e.step(10)
    e.inject_fault(FaultSpec(id="m", type="outage", target="disk"))
    e.step(2)
    assert e.latest().samples["svc"].status is H.DOWN
    e.recover_fault("m")
    e.step(10)
    assert e.faults.instances["m"].state in (FaultState.RECOVERING, FaultState.RESOLVED)
    assert e.latest().samples["svc"].status is not H.DOWN
    with pytest.raises(ValueError):
        e.inject_fault(FaultSpec(id="m", type="outage", target="disk"))
    with pytest.raises(TopologyError):
        e.inject_fault(FaultSpec(id="z", type="outage", target="nope"))


def test_runner_pause_resume_speed(scenario):
    e = SimulationEngine(scenario)
    r = SimulationRunner(e)
    r.set_speed(1_000_000)
    r.start()
    import time
    deadline = time.time() + 5
    while e.status is not SimStatus.COMPLETED and time.time() < deadline:
        time.sleep(0.02)
    r.stop()
    assert e.status is SimStatus.COMPLETED
    with pytest.raises(ValueError):
        r.set_speed(0)
    e.reset(); r2 = SimulationRunner(e); r2.set_speed(1_000_000); r2.start(); r2.pause(); n = len(e.history); import time as t; t.sleep(0.1)
    assert e.status is SimStatus.PAUSED and len(e.history) - n <= 1
    r2.stop()
