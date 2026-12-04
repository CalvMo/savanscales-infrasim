# Roadmap

Each milestone shipped with tests and doc updates.

1. **M1 – Domain & impact** ✔ models, validation (unique ids, no cycles), dependency groups, propagation, what-if. `tests/test_domain.py`
2. **M2 – Engine & telemetry** ✔ SimPy clock, step/pause/resume/reset/speed, deterministic metrics, 7 fault types. `tests/test_faults_telemetry.py`, `tests/test_engine.py`
3. **M3 – Events, recovery, persistence, scenarios** ✔ event log with root cause, warm-up recovery, SQLite, built-in scenarios, exact replay. `tests/test_persistence_scenarios.py`
4. **M4 – API & dashboard** ✔ REST, HTMX dashboard, Plotly topology/metrics/timeline. `tests/test_api.py`

5. **M5 – Scenario import/export** ✔ versioned JSON, API + CLI + dashboard, run-snapshot export. `tests/test_scenario_io.py`
6. **M6 – Multi-run comparison** ✔ deltas vs reference run, grouped bars, metric overlays. `tests/test_comparison.py`

7. **M7 – Stochastic faults, saturation, retry storms** ✔ MTBF/MTTR generators, capacity model with overload crashes and demand surges, metastable retry amplification. `tests/test_fault_generators.py`, `tests/test_capacity_retry.py`
8. **M8 – Live mitigations** ✔ set_retries / scale_out / shed_load / restart, scripted or applied live, recorded for exact replay. `tests/test_mitigations.py`

9. **M9 – Rule-triggered autoscaling** ✔ threshold policies with lag, cooldown, hysteresis; regenerated on replay. `tests/test_autoscaling.py`
10. **M10 – Comparison report export** ✔ shareable HTML (charts) / Markdown / PDF report of 2-6 runs: findings, config levers, headline and per-service deltas. `tests/test_report.py`
11. **M11 – Scheduled report generation** ✔ interval schedules run scenarios headless in a background thread, store html/md/pdf reports with retention; REST, dashboard panel, `infrasim run-schedules`. `tests/test_schedules.py`
12. **M12 – SLO tracking** ✔ per-service availability/latency/error SLOs, error budgets, burn-rate alerts as events, burn-down chart, saved-run re-evaluation, report section. `tests/test_slo.py`

Possible next steps: scheduled/predictive scaling, per-dependency retry settings, correlated
failures (shared power/rack domains).
