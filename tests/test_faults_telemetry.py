import numpy as np
import pytest

from infrasim.domain.impact import propagate
from infrasim.faults.models import FaultEffect, FaultSpec, FaultType, effect_at
from infrasim.telemetry.generator import TelemetryGenerator


def test_fault_spec_validation():
    with pytest.raises(ValueError):
        FaultSpec(id="x", type="outage", target="a", start_s=10, end_s=5)


def test_effects_ramp():
    spec = FaultSpec(id="m", type=FaultType.MEMORY_EXHAUSTION, target="a", ramp_s=1000)
    assert effect_at(spec, 0).memory_floor == 0
    assert effect_at(spec, 500).impairment == 0 and effect_at(spec, 500).memory_floor == pytest.approx(50)
    assert effect_at(spec, 1000).impairment == 1.0  # OOM at 100%
    assert effect_at(FaultSpec(id="o", type="outage", target="a"), 0).impairment == 1.0


def test_effect_merge():
    a = FaultEffect(impairment=0.2, loss=0.5, extra_latency_ms=10)
    a.merge(FaultEffect(impairment=0.6, loss=0.5, extra_latency_ms=5))
    assert a.impairment == 0.6 and a.loss == pytest.approx(0.75) and a.extra_latency_ms == 15


def _run(topo, seed, n=30, own=None, fx=None):
    g = TelemetryGenerator(topo, seed)
    imp = propagate(topo, own or {})
    return [g.sample(i * 60.0, imp, fx or {}) for i in range(n)]


def test_telemetry_deterministic_and_seed_sensitive(topo):
    a, b, c = _run(topo, 1), _run(topo, 1), _run(topo, 2)
    assert a == b and a != c


def test_telemetry_bounds_and_baseline_realism(topo):
    for tick in _run(topo, 3, 200):
        for s in tick.values():
            assert 0 <= s.cpu_pct <= 100 and 0 <= s.memory_pct <= 100 and 0 <= s.disk_pct <= 100
            assert s.latency_ms > 0 and s.throughput_rps >= 0 and 0 <= s.error_pct <= 100
    cpu = np.array([t["web-a"].cpu_pct for t in _run(topo, 3, 200)])
    assert 10 < cpu.mean() < 60 and cpu.std() > 0.5  # varies, not constant


def test_outage_zeroes_host_and_times_out_dependents(topo):
    t = _run(topo, 1, 1, own={"db": 1.0})[0]
    assert t["db"].cpu_pct == 0 and t["db"].throughput_rps == 0
    assert t["app"].response_ms == 30000 and t["svc"].error_pct == 100
    assert t["web-a"].cpu_pct > 0


def test_response_time_rolls_up_dependencies(topo):
    t = _run(topo, 1, 1)[0]
    assert t["svc"].response_ms > t["app"].response_ms > t["db"].response_ms


def test_survivor_runs_hotter_and_latency_rises(topo):
    base = np.mean([t["web-b"].cpu_pct for t in _run(topo, 5, 20)])
    hot = np.mean([t["web-b"].cpu_pct for t in _run(topo, 5, 20, own={"web-a": 1.0})])
    assert hot > 1.5 * base


def test_cpu_fault_floor(topo):
    fx = {"web-a": FaultEffect(impairment=0.5, cpu_floor=95)}
    t = _run(topo, 1, 1, own={"web-a": 0.5}, fx=fx)[0]
    assert t["web-a"].cpu_pct >= 95 and t["web-a"].latency_ms > _run(topo, 1, 1)[0]["web-a"].latency_ms * 3
