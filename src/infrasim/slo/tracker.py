"""Incremental SLO evaluation: error-budget consumption, burn rate, and budget alerts."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Mapping, Sequence

from ..events.log import EventLog
from ..events.models import EventType, Severity
from .models import SLO

BUDGET_LEVELS = ((50.0, Severity.WARNING), (90.0, Severity.MINOR), (100.0, Severity.MAJOR))
REARM_MARGIN = 5.0  # budget must fall this many points below a level before it can alert again


@dataclass
class SLOStatus:
    id: str
    service: str
    sli: str
    objective_pct: float
    window_s: float
    sli_pct: float            # measured good share inside the window
    budget_s: float           # allowed bad seconds in the window
    consumed_s: float
    consumed_pct: float       # of the error budget (>= 100 means exhausted)
    remaining_pct: float
    burn_rate: float          # 1.0 = consuming budget exactly as fast as it is allowed
    state: str                # ok | burning | exhausted
    exhausted_at_s: float | None

    def as_dict(self) -> dict:
        return asdict(self)


class SLOTracker:
    def __init__(self, slos: Sequence[SLO], tick_s: float, duration_s: float, log: EventLog | None = None):
        self.slos, self.tick_s, self.duration_s, self.log = list(slos), tick_s, duration_s, log
        self._cum: dict[str, list[float]] = {s.id: [0.0] for s in self.slos}   # prefix sums of bad seconds
        self.series: dict[str, list[tuple[float, float]]] = {s.id: [] for s in self.slos}  # (t, remaining_pct)
        self._levels: dict[str, set[float]] = {s.id: set() for s in self.slos}
        self._burning: dict[str, bool] = {s.id: False for s in self.slos}
        self._exhausted_at: dict[str, float | None] = {s.id: None for s in self.slos}

    def _window_ticks(self, seconds: float, n: int) -> int:
        return min(n, max(1, math.ceil(seconds / self.tick_s)))

    def status(self, slo: SLO) -> SLOStatus:
        cum = self._cum[slo.id]
        n = len(cum) - 1
        window = slo.window_s or self.duration_s
        allowed = (100.0 - slo.objective_pct) / 100.0  # not 1 - x/100: avoids float error at exact budget
        budget_s = allowed * window
        w = self._window_ticks(window, n) if n else 0
        bad = cum[n] - cum[n - w] if n else 0.0
        observed = w * self.tick_s
        consumed_pct = 100.0 * bad / budget_s
        bw = self._window_ticks(slo.burn_window_s, n) if n else 0
        burn = ((cum[n] - cum[n - bw]) / (bw * self.tick_s)) / allowed if bw else 0.0
        state = "exhausted" if consumed_pct >= 100.0 - 1e-9 else "burning" if burn >= slo.burn_alert else "ok"
        return SLOStatus(slo.id, slo.service, slo.sli.value, slo.objective_pct, window,
                         100.0 * (1.0 - bad / observed) if observed else 100.0, budget_s, bad, consumed_pct,
                         100.0 - consumed_pct, burn, state, self._exhausted_at[slo.id])

    def statuses(self) -> list[SLOStatus]:
        return [self.status(s) for s in self.slos]

    def observe(self, t: float, samples: Mapping[str, object]) -> None:
        """Record one tick. `samples` maps service id -> object with impairment/response_ms/error_pct."""
        for slo in self.slos:
            smp = samples.get(slo.service)
            if smp is None:
                continue
            cum = self._cum[slo.id]
            cum.append(cum[-1] + (1.0 - slo.good_fraction(smp)) * self.tick_s)
            st = self.status(slo)
            self.series[slo.id].append((t, st.remaining_pct))
            if st.state == "exhausted" and self._exhausted_at[slo.id] is None:
                self._exhausted_at[slo.id] = t
                st.exhausted_at_s = t
            if self.log is not None:
                self._alerts(t, slo, st)

    def _alerts(self, t: float, slo: SLO, st: SLOStatus) -> None:
        crossed = self._levels[slo.id]
        for level, sev in BUDGET_LEVELS:
            if st.consumed_pct >= level - 1e-9 and level not in crossed:
                crossed.add(level)
                what = "error budget exhausted" if level >= 100 else f"{level:.0f}% of error budget consumed"
                self.log.emit(t, sev, EventType.SLO, slo.id,
                              f"SLO {slo.id} ({slo.service} {slo.sli.value} >= {slo.objective_pct:g}%): {what}", [slo.service])
            elif st.consumed_pct < level - REARM_MARGIN:
                crossed.discard(level)
        burning = st.burn_rate >= slo.burn_alert
        if burning != self._burning[slo.id]:
            self._burning[slo.id] = burning
            if burning:
                self.log.emit(t, Severity.WARNING, EventType.SLO, slo.id,
                              f"SLO {slo.id}: burning error budget at {st.burn_rate:.1f}x the sustainable rate", [slo.service])
            else:
                self.log.emit(t, Severity.INFO, EventType.SLO, slo.id, f"SLO {slo.id}: burn rate back to {st.burn_rate:.1f}x", [slo.service])


def evaluate_rows(slos: Sequence[SLO], tick_s: float, duration_s: float, rows: Mapping[str, Sequence]) -> SLOTracker:
    """Evaluate SLOs over stored per-service rows (ts-ordered, objects with impairment/response_ms/error_pct)."""
    tr = SLOTracker(slos, tick_s, duration_s)
    ticks = min((len(rows[s.service]) for s in slos if s.service in rows), default=0)
    for i in range(ticks):
        tr.observe(rows[next(iter(rows))][i].ts, {svc: r[i] for svc, r in rows.items()})
    return tr
