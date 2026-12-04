# Roadmap

Each milestone shipped with tests and doc updates.

1. **M1 – Domain & impact** ✔ models, validation (unique ids, no cycles), dependency groups, propagation, what-if. `tests/test_domain.py`
2. **M2 – Engine & telemetry** ✔ SimPy clock, step/pause/resume/reset/speed, deterministic metrics, 7 fault types. `tests/test_faults_telemetry.py`, `tests/test_engine.py`
3. **M3 – Events, recovery, persistence, scenarios** ✔ event log with root cause, warm-up recovery, SQLite, built-in scenarios, exact replay. `tests/test_persistence_scenarios.py`
4. **M4 – API & dashboard** ✔ REST, HTMX dashboard, Plotly topology/metrics/timeline. `tests/test_api.py`

5. **M5 – Scenario import/export** ✔ versioned JSON, API + CLI + dashboard, run-snapshot export. `tests/test_scenario_io.py`
6. **M6 – Multi-run comparison** ✔ deltas vs reference run, grouped bars, metric overlays. `tests/test_comparison.py`

Possible next steps: stochastic fault generators
(MTBF/MTTR), capacity-driven saturation faults, retry-storm amplification between tiers.
