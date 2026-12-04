# Architecture

## Module boundaries (`src/infrasim/`)

| Package | Responsibility | Depends on |
|---|---|---|
| `domain` | Pydantic models (`Component`, `Dependency`, `TopologyDefinition`), `Topology` (NetworkX DAG, validation, eval order), `impact.propagate` (pure function) | – |
| `faults` | `FaultSpec`, `effect_at` (time profile of each fault type), `FaultManager` (SimPy lifecycle: scheduled → active → recovering → resolved) | domain, events |
| `telemetry` | `TelemetryGenerator`: per-component seeded RNG, diurnal demand, queueing latency, response-time roll-up | domain, faults |
| `events` | `Event`, `Severity`, `EventLog` | – |
| `scenarios` | `ScenarioDefinition` (topology + faults + seed + timing), reference enterprise topology, built-in scenarios | domain, faults |
| `engine` | `SimulationEngine` (clock + tick pipeline), `SimulationRunner` (real-time pacing thread), `analysis.service_impacts` | all above |
| `persistence` | SQLAlchemy schema + `Repository` (scenarios, runs, metrics, events, replay, checksum) | engine |
| `viz` | Plotly figure builders | engine |
| `api` | FastAPI app: `rest.py` (JSON), `ui.py` (HTMX partials), `state.py` (active simulation) | everything |

Dependencies point downward only; `domain` knows nothing about simulation time.

## Data flow per tick

```
SimPy fault processes (exact times) ──► FaultManager.effects(t)
        │ own impairment per component
        ▼
 impact.propagate(topology, own)  ──► effective impairment, status, root causes, load multipliers
        ▼
 TelemetryGenerator.sample(t, ...) ──► Sample per component (cpu/mem/disk/net/latency/throughput/response/errors)
        ▼
 event detection (state changes, threshold breaches) ──► EventLog ──► listeners
        ▼
 history (in memory) ──► Repository.save_run (on demand)
```

## Key behaviours and modelling choices

* **Impairment** ∈ [0,1] per component (0 healthy, 1 down); ≥0.99 = DOWN, ≥0.05 = DEGRADED.
* **Dependencies**: `hard` (needed) or `soft` (degrades to at most 0.4). Hard dependencies sharing a `group` are
  redundant peers – the dependent fails only when all fail, a partial loss costs a 25 % × (fraction down) failover
  penalty, and survivors absorb the load (`n/(n-k)` multiplier, capped at 4×), raising CPU and latency.
* **Faults** are SimPy processes, so they start/stop at exact times between ticks. Ramped faults (memory leak,
  disk fill, CPU) escalate over `ramp_s`; memory/disk reaching ~100 % cause an outage.
* **Recovery**: clearing a fault enters a `recovery_s` warm-up: impairment decays linearly and CPU runs hot
  (cold caches). Dependents recover progressively as their dependencies do.
* **Telemetry realism**: diurnal demand, AR(1)-smoothed noise, utilisation-driven queueing latency,
  response time = own latency + slowest dependency group, timeouts (30 s) when down.
* **Determinism**: each component has its own RNG stream from `SeedSequence([seed, sha256(id)])`, with a fixed
  number of draws per tick. Same scenario + seed ⇒ bit-identical history; step size is irrelevant.
* **Replay**: a stored run keeps a snapshot of the scenario *including manually injected/recovered faults* (recorded
  with an explicit 1 ms offset so ordering relative to ticks is reproducible) and a SHA-256 checksum of telemetry and
  events. `POST /api/runs/{id}/replay` re-executes and reports whether the checksum matches.
* **Concurrency**: the runner thread and API handlers share the engine under an `RLock`.

## Technology notes

SimPy drives time and fault processes; NetworkX holds the topology; SQLAlchemy 2 + SQLite stores scenarios, runs,
metrics and events; Pydantic validates scenario files and API bodies; NumPy supplies seeded noise; Plotly renders
topology, metric, service and incident-timeline charts; Jinja2 + HTMX poll server-rendered partials.
