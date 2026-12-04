"""Expansion of stochastic fault generators into concrete, reproducible fault specs."""
from __future__ import annotations

import hashlib

import numpy as np

from ..domain.topology import Topology
from .models import FaultGenerator, FaultSpec


def _h(text: str) -> int:
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big")


def expand_generators(generators: list[FaultGenerator], topology: Topology, seed: int, duration_s: float) -> list[FaultSpec]:
    """One independent RNG stream per (generator, target). Faults on a target never overlap
    (the next failure clock starts when the previous repair completes)."""
    specs: list[FaultSpec] = []
    for gen in generators:
        targets = sorted(set(gen.targets) | {c.id for c in topology.components.values() if c.kind in gen.kinds})
        for target in targets:
            topology.require(target)
            rng = np.random.default_rng(np.random.SeedSequence([seed, _h("faultgen"), _h(gen.id), _h(target)]))
            t, n = gen.start_after_s, 0
            while True:
                t += float(rng.exponential(gen.mtbf_s))
                if t >= duration_s:
                    break
                repair = max(gen.min_repair_s, float(rng.exponential(gen.mttr_s)))
                start = round(t, 1)
                n += 1
                specs.append(FaultSpec(id=f"gen-{gen.id}-{target}-{n}", type=gen.type, target=target, start_s=start,
                                       end_s=round(start + repair, 1), severity=gen.severity, ramp_s=gen.ramp_s,
                                       recovery_s=gen.recovery_s, extra_latency_ms=gen.extra_latency_ms))
                t += repair + gen.recovery_s  # next failure only after the component is fully back
    return sorted(specs, key=lambda f: (f.start_s, f.id))
