# Database schema (SQLite via SQLAlchemy)

| Table | Columns |
|---|---|
| `scenarios` | `id` PK, `name` UNIQUE, `description`, `definition` JSON (full `ScenarioDefinition`), `created_at` |
| `runs` | `id` PK, `scenario_name`, `seed`, `status`, `sim_time`, `tick_s`, `checksum`, `definition` JSON (snapshot incl. executed faults), `summary` JSON (per-service impact), `created_at` |
| `metric_samples` | `id` PK, `run_id` FK→runs (cascade), `ts`, `component_id`, `cpu_pct`, `memory_pct`, `disk_pct`, `network_mbps`, `latency_ms`, `throughput_rps`, `response_ms`, `error_pct`, `impairment`, `status`; index `(run_id, component_id, ts)` |
| `events` | `id` PK, `run_id` FK→runs, `seq`, `ts`, `severity` (0–4), `type`, `source`, `message`, `components` JSON, `fault_id` |

Topology and faults live inside the scenario/run JSON documents rather than relational tables: they are always
loaded and validated as a unit, and snapshotting keeps old runs replayable after a scenario is edited.

## Scenario JSON

```json
{"name": "...", "seed": 42, "duration_s": 7200, "tick_s": 60, "start_hour": 8,
 "topology": {"components": [{"id": "db-1", "kind": "database"}],
              "dependencies": [{"source": "app", "target": "db-1", "kind": "hard", "group": ""}]},
 "faults": [{"id": "f1", "type": "outage", "target": "db-1", "start_s": 900, "end_s": 2700, "recovery_s": 600}]}
```

### Optional scenario sections

```json
"fault_generators": [{"id": "server-crash", "type": "outage", "kinds": ["server"], "mtbf_s": 7200, "mttr_s": 900}],
"demand_surges":    [{"start_s": 1200, "end_s": 3600, "multiplier": 3.5, "ramp_s": 600}],
"retry_policy":     {"max_retries": 3, "disable_at_s": 4500},
"capacity_policy":  {"crash_ratio": 1.6, "crash_ticks": 2, "restart_s": 300},
"autoscaling":     [{"id": "tier", "kinds": ["server", "application", "database"], "scale_out_above": 75, "scale_in_below": 35, "max_scale": 6}],
"mitigations":      [{"id": "scale-db", "type": "scale_out", "at_s": 2700, "target": "db-primary", "value": 2.2, "delay_s": 300}]
```
Components accept `baseline.capacity_rps`. `metric_samples` gained `utilization_pct`, `retry_factor` and `capacity_scale`; databases created by
older versions are migrated automatically (columns added on startup). Runs saved before this change replay as "not identical"
because their stored checksum predates the new metrics.

## Import / export format

Files are versioned envelopes (`format: "infrasim.scenario"`, `version: 1`) around the scenario JSON above; bare
scenario objects are also accepted on import. Import validates the schema, rejects dependency cycles and faults
targeting unknown components, caps files at 5 MB, and never executes anything from the file.

* API: `GET /api/scenarios/{name}/export`, `POST /api/scenarios/import?overwrite=` (multipart `file`),
  `GET /api/runs/{id}/export` (a run's snapshot incl. manually injected faults, as a reusable scenario).
* CLI: `infrasim export <name> [-o file]`, `infrasim import <file> [--overwrite]`.
* Dashboard: "Scenarios" panel with export links and an upload form.

## Run comparison

`GET /api/runs/compare/report?ids=1,2,3[&format=html|md|pdf&component=&metric=&offline=true]` downloads a report (HTML with Plotly charts, CDN-loaded unless `offline=true` embeds plotly.js; Markdown tables, or a PDF with native charts). CLI: `infrasim report <run ids> [--format html|md|pdf] [--offline] [-o file]`.

`GET /api/runs/compare?ids=1,2,3[&component=svc-ordering&metric=response_ms]` compares 2-6 saved runs; the first id
is the reference. Returns per-service availability, downtime, degraded time, peak response and lost requests for each
run with deltas against the reference, the components common to all runs, and (optionally) a per-run metric series.
The dashboard's "Run comparison" panel renders availability, downtime and lost-request bars plus a metric overlay
for any component/metric. Typical uses: baseline vs incident, same scenario with different seeds, before/after a
topology change.

## REST summary

`/api/scenarios` (GET/POST/DELETE), `/api/simulation/{load,start,pause,resume,step,run,reset,speed,save}`,
`/api/faults` (+`/{id}/recover`), `/api/mitigations` (GET list, POST apply now), `/api/autoscaling`, `/api/state`, `/api/topology`, `/api/components/{id}/metrics`, `/api/events`,
`/api/impact/{id}` (what-if), `/api/services/impact`, `/api/runs` (+`/{id}`, `/events`, `/metrics/{cid}`, `/replay`, `/load`).
Interactive docs at `/docs`.

## Scheduled reports
Tables `report_schedules` (name, definition JSON, enabled, next/last run, last_error, run_count) and `generated_reports`
(schedule_name, fmt, filename, run_ids, size, content BLOB). A `ReportSchedule` names 2-6 scenarios (first = reference), an
`interval_s`, `formats` (html/md/pdf), optional `component`/`metric`, `keep` (reports retained per schedule; pruning also deletes runs
only the pruned reports referenced) and `vary_seed` (seed + execution count; default off, so runs are reproducible).
The server's scheduler thread polls every 5 s and runs due schedules; the next run is one interval after the previous one *finished*.
A failing job records `last_error` and is retried at the next interval without affecting other schedules.

* `GET/POST /api/schedules` (POST creates or replaces; 422 for unknown scenarios), `POST /api/schedules/{name}/run`,
  `POST /api/schedules/{name}/enabled?value=bool`, `DELETE /api/schedules/{name}`.
* `GET /api/reports[?schedule=name]`, `GET /api/reports/{id}/download`.
* CLI: `infrasim run-schedules [--name N] [--out-dir DIR] [--db URL]`.

## SLOs
`ScenarioDefinition.slos` is a list of `SLO` objects (`id`, `service` = a business service, `sli`, `objective_pct`, `threshold_ms`,
`window_s`, `burn_window_s`, `burn_alert`). SLIs: `availability` (good = 1 - impairment, the same basis as service availability),
`latency` (a tick is good when `response_ms <= threshold_ms`), `errors` (good = 1 - error_pct/100). The error budget is
`(100 - objective)%` of the window; `window_s` omitted means the whole run, otherwise a rolling window. Burn rate is the bad-time
share over `burn_window_s` divided by the allowed share (1.0 = sustainable).

During a run the engine emits `slo` events: budget 50 % (warning), 90 % (minor), exhausted (major), and burn-rate alert raised /
cleared. Levels re-arm only after the budget falls 5 points below them. Because the tracker is part of the deterministic tick
pipeline, SLO events are covered by the run checksum.

* `GET /api/slos[?series=true]` live status of the active simulation (`state`: ok / burning / exhausted).
* `GET /api/runs/{id}/slos[?series=true]` re-evaluates a saved run from its stored telemetry.
* Comparison reports gain an "SLO compliance" table when the compared runs define SLOs.

