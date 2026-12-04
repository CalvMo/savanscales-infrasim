# Architecture

## Module boundaries (`src/infrasim/`)

| Package | Responsibility | Depends on |
|---|---|---|
| `domain` | Pydantic models (`Component`, `Dependency`, `TopologyDefinition`), `Topology` (NetworkX DAG, validation, eval order), `impact.propagate` (pure function) | – |
| `faults` | `FaultSpec`, `effect_at` (time profile of each fault type), `FaultManager` (SimPy lifecycle: scheduled → active → recovering → resolved) | domain, events |
| `telemetry` | `TelemetryGenerator`: per-component seeded RNG, diurnal demand, queueing latency, response-time roll-up | domain, faults |
| `events` | `Event`, `Severity`, `EventLog` | – |
| `autoscaling` | `AutoscalePolicy` (threshold rules) and `Autoscaler` (evaluates them each tick, issues scale mitigations) | mitigations, telemetry |
| `mitigations` | `MitigationSpec` and `MitigationManager`: operator/scripted actions applied by SimPy processes at exact times | domain, faults, events |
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

## Capacity, saturation and retry storms (`domain/capacity.py`)

Each component has a `capacity_rps` (default: headroom x baseline throughput; none for business services).
Per tick, `solve()` computes offered load = demand x load multiplier x baseline throughput x retry amplification `A`.

* **Saturation:** utilisation `u = offered / capacity`. Above 1 the component sheds load
  (`shed = 1 - cap_eff / offered`, capped at 90 %) and wastes capacity (congestion collapse: usable capacity falls up to 50 %).
  Shedding is an own impairment, so it propagates through dependencies like any other failure. CPU pins near 100 % and
  latency follows queueing theory.
* **Retry amplification:** callers retrying a failing hard dependency multiply its load by
  `A(p, k) = (1 - p^(k+1)) / (1 - p)` with `p` the dependency's failure probability and `k` the scenario's `retry_policy.max_retries`.
* **Metastable failure:** shedding raises `p`, which raises `A`, which raises load: a feedback loop with two stable
  states. The solver warm-starts from the previous tick, so a brief trigger can tip the system into the storm state, and
  it stays there after the trigger is gone until retries are disabled (`retry_policy.disable_at_s`, a circuit-breaker
  rollout) or demand falls far enough.
* **Overload crash:** utilisation above `capacity_policy.crash_ratio` for `crash_ticks` consecutive ticks crashes the
  component (an engine-generated `auto-overload-*` outage with restart + warm-up). Peers absorb its load, which can cascade;
  a restarted component can crash-loop while the surge lasts. Replays regenerate these deterministically, so they are not stored.
* **Demand surges** (`demand_surges`): time-bounded traffic multipliers with a ramp (flash crowds, batch windows).

New telemetry: `utilization_pct` (offered / capacity) and `retry_factor` (A).

## Stochastic fault generation (`faults/generator.py`)

A `FaultGenerator` is a failure process per target: exponential time-to-failure (mean `mtbf_s`) and exponential
repair time (mean `mttr_s`, floored by `min_repair_s`). Targets are listed explicitly or chosen by component kind. At engine build
time generators expand into concrete `FaultSpec`s (ids `gen-<generator>-<target>-<n>`) using one RNG stream per
(seed, generator, target); a target's next failure clock only starts after its previous repair and recovery warm-up, so faults never
overlap. Saved runs store the expanded faults and an empty generator list, so replay is exact and independent of generator code.

## Live mitigations (`mitigations/`)

Actions taken during a run, either scripted in the scenario (`mitigations: [{id, type, at_s, ...}]`) or applied live from the
dashboard / `POST /api/mitigations`:

| Type | Parameters | Effect |
|---|---|---|
| `set_retries` | `value` = max retries | overrides the scenario retry policy (0 = circuit breaker) |
| `scale_out` | `target`, `value` = capacity factor, `delay_s` = provisioning time | capacity ramps linearly to `base x factor` (1.0 reverts) |
| `shed_load` | `value` = admitted fraction (0-1] | edge admission control; rejected demand shows up as lost requests (1.0 reverts) |
| `restart` | `target`, `delay_s` = down-time (default 60 s) | clears active faults on the target, takes it down briefly, then 2 min warm-up |

`restart` deliberately does not cure a retry storm: the component comes back into the same retry traffic, so the storm re-forms.
Breaking the loop needs `set_retries`, `scale_out` or `shed_load`.

Live mitigations take effect 1 ms after the current instant and are appended to the run's mitigation list, so a saved run
snapshot contains the complete operator timeline and replays exactly. Restart outages are engine-generated (`auto-restart-*`)
and regenerated on replay rather than stored.

## Autoscaling (`autoscaling/`)

Scenario `autoscaling: [{id, targets | kinds, metric, scale_out_above, scale_in_below, out_for_s, in_for_s, step, min_scale, max_scale, provision_s, cooldown_s}]`.
After each tick the autoscaler checks every target's metric (`utilization_pct` by default; `cpu_pct`, `response_ms`, `error_pct`, `memory_pct` also allowed):

* **Scale out** when the metric stays above `scale_out_above` for `out_for_s`: capacity factor `+step` (replicas), capped at `max_scale`,
  effective after `provision_s` (linear ramp - the lag during which the system is still overloaded).
* **Scale in** when it stays below `scale_in_below` for `in_for_s` (much longer by default, to avoid flapping): `-step`, floored at `min_scale`, immediate.
* **Cooldown** `cooldown_s` between actions on the same target; hysteresis is enforced (`scale_in_below < scale_out_above`).

Decisions are issued as `scale_out` mitigations with ids `auto-scale-*` and logged as `autoscale` events explaining the trigger.
They are a pure function of the telemetry, so replay regenerates them: run snapshots store the policies and any *manual*
mitigations, never the generated actions. Manual and automatic scaling coexist (the autoscaler steps from the desired capacity the
target is heading to). The `capacity_scale` metric records the factor over time. `GET /api/autoscaling` reports policies, per-target
scale-out/in counts and current factors; the dashboard header shows a chip for every scaled component.

## Technology notes

SimPy drives time and fault processes; NetworkX holds the topology; SQLAlchemy 2 + SQLite stores scenarios, runs,
metrics and events; Pydantic validates scenario files and API bodies; NumPy supplies seeded noise; Plotly renders
topology, metric, service and incident-timeline charts; Jinja2 + HTMX poll server-rendered partials.
