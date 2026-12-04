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

## REST summary

`/api/scenarios` (GET/POST/DELETE), `/api/simulation/{load,start,pause,resume,step,run,reset,speed,save}`,
`/api/faults` (+`/{id}/recover`), `/api/state`, `/api/topology`, `/api/components/{id}/metrics`, `/api/events`,
`/api/impact/{id}` (what-if), `/api/services/impact`, `/api/runs` (+`/{id}`, `/events`, `/metrics/{cid}`, `/replay`, `/load`).
Interactive docs at `/docs`.
