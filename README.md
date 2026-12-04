# InfraSim

Self-contained, deterministic infrastructure simulation: model an enterprise estate, generate realistic
telemetry, inject faults, and measure how failures propagate to applications and business services.
No authentication, accounts or external secrets; everything runs locally with SQLite.

## Quick start (Windows PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[dev]"
.\.venv\Scripts\infrasim serve          # dashboard at http://127.0.0.1:8000
.\.venv\Scripts\infrasim run db-primary-outage   # headless: events + service impact table
.\.venv\Scripts\python -m pytest        # 144 tests
```

## Milestone status

| # | Milestone | Status |
|---|-----------|--------|
| M1 | Domain models, topology graph, dependency + impact propagation | done |
| M2 | SimPy engine (step/pause/resume/reset/speed), deterministic telemetry, fault injection | done |
| M3 | Events, recovery simulation, SQLite persistence, scenarios, exact replay | done |
| M4 | FastAPI REST API, HTMX + Plotly dashboard (topology, metrics, timeline) | done |
| M5 | Scenario import/export (JSON; API, CLI, dashboard) | done |
| M6 | Multi-run comparison charts and deltas | done |
| M7 | Stochastic fault generators, capacity saturation, retry-storm amplification | done |
| M8 | Live mitigations (retries, scale-out, load shedding, restart), recorded for replay | done |
| M9 | Rule-triggered autoscaling | done |
| M10 | Comparison report export | done |
| M11 | Scheduled report generation | done |
| M12 | SLO tracking and error budgets | done |

Export a comparison report: `infrasim report 1 2 3 [--format md|pdf] [--offline] [-o file]` (or the report links under the dashboard comparison).

SLOs: add `slos` to a scenario (availability, latency or error-rate targets per business service); the dashboard shows budget used, burn rate and a burn-down chart, `GET /api/slos` returns them, and comparison reports include an SLO compliance table.

Scheduled reports: add a schedule in the dashboard (or `POST /api/schedules`); the server runs its scenarios every N minutes and stores HTML/MD/PDF comparison reports. Without a server: `infrasim run-schedules [--name N] [--out-dir DIR]` (cron-friendly).

Share scenarios: `infrasim export compound-incident -o my.json`, then `infrasim import my.json` (or use the dashboard).

Built-in scenarios: `baseline`, `db-primary-outage`, `core-switch-failure`, `web-tier-memory-leak`,
`storage-exhaustion-cascade`, `network-degradation`, `compound-incident`, `flash-crowd-overload`, `flash-crowd-autoscaled`,
`retry-storm`, `retry-storm-mitigated`, `random-failures`.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/SCHEMA.md](docs/SCHEMA.md), [docs/ROADMAP.md](docs/ROADMAP.md).

## License

MIT, see [LICENSE](LICENSE).
