"""SQLAlchemy schema and repository for scenarios, runs, metrics and events (SQLite)."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, Float, LargeBinary, ForeignKey, Index, Integer, String, Text, create_engine, delete, inspect, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, defer, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool

from ..engine.analysis import service_impacts
from ..engine.simulation import AUTO_PREFIX, SimulationEngine
from ..events.models import Event, EventType, Severity
from ..scenarios.models import ScenarioDefinition
from ..telemetry.generator import Sample
from ..domain.models import HealthStatus


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class ScenarioRow(Base):
    __tablename__ = "scenarios"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    definition: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(default=_now)


class RunRow(Base):
    __tablename__ = "runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scenario_name: Mapped[str] = mapped_column(String(120))
    seed: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    sim_time: Mapped[float] = mapped_column(Float)
    tick_s: Mapped[float] = mapped_column(Float)
    checksum: Mapped[str] = mapped_column(String(64))
    definition: Mapped[dict] = mapped_column(JSON)  # full snapshot incl. manually injected faults
    summary: Mapped[list] = mapped_column(JSON)     # per-service impact
    created_at: Mapped[datetime] = mapped_column(default=_now)


class MetricRow(Base):
    __tablename__ = "metric_samples"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    ts: Mapped[float] = mapped_column(Float)
    component_id: Mapped[str] = mapped_column(String(64))
    cpu_pct: Mapped[float] = mapped_column(Float)
    memory_pct: Mapped[float] = mapped_column(Float)
    disk_pct: Mapped[float] = mapped_column(Float)
    network_mbps: Mapped[float] = mapped_column(Float)
    latency_ms: Mapped[float] = mapped_column(Float)
    throughput_rps: Mapped[float] = mapped_column(Float)
    response_ms: Mapped[float] = mapped_column(Float)
    error_pct: Mapped[float] = mapped_column(Float)
    impairment: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(10))
    utilization_pct: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    retry_factor: Mapped[float] = mapped_column(Float, default=1.0, server_default="1")
    capacity_scale: Mapped[float] = mapped_column(Float, default=1.0, server_default="1")
    __table_args__ = (Index("ix_metric_run_comp_ts", "run_id", "component_id", "ts"),)


class EventRow(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    ts: Mapped[float] = mapped_column(Float)
    severity: Mapped[int] = mapped_column(Integer)
    type: Mapped[str] = mapped_column(String(40))
    source: Mapped[str] = mapped_column(String(64))
    message: Mapped[str] = mapped_column(Text)
    components: Mapped[list] = mapped_column(JSON)
    fault_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ScheduleRow(Base):
    __tablename__ = "report_schedules"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    definition: Mapped[dict] = mapped_column(JSON)  # ReportSchedule fields
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    next_run_at: Mapped[datetime | None] = mapped_column(nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")
    run_count: Mapped[int] = mapped_column(Integer, default=0)


class ReportRow(Base):
    __tablename__ = "generated_reports"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    schedule_name: Mapped[str] = mapped_column(String(64), index=True)
    fmt: Mapped[str] = mapped_column(String(8))
    filename: Mapped[str] = mapped_column(String(160))
    run_ids: Mapped[list] = mapped_column(JSON)
    size: Mapped[int] = mapped_column(Integer, default=0)
    content: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(default=_now)


def checksum_of(engine: SimulationEngine) -> str:
    """Stable fingerprint of a run's telemetry and events (used to prove replay determinism)."""
    h = hashlib.sha256()
    for tk in engine.history:
        for cid in sorted(tk.samples):
            s = tk.samples[cid]
            h.update(f"{s.ts:.3f}|{cid}|" .encode())
            h.update(("|".join(f"{getattr(s, m):.4f}" for m in Sample.METRICS) + f"|{s.status.value}\n").encode())
    for ev in engine.log.events:
        h.update(f"{ev.ts:.3f}|{ev.severity}|{ev.type}|{ev.source}|{ev.message}\n".encode())
    return h.hexdigest()


def scenario_snapshot(engine: SimulationEngine) -> ScenarioDefinition:
    """Scenario with the exact fault timeline that executed (including manual injections)."""
    # Stochastic generators are already expanded into concrete faults, and overload crashes
    # re-occur deterministically on replay, so neither generators nor auto faults are stored.
    specs = [i.spec for i in engine.faults.instances.values() if not i.spec.id.startswith(AUTO_PREFIX)]
    mitigations = [i.spec for i in engine.mitigations.instances.values() if not i.spec.id.startswith(AUTO_PREFIX)]
    return engine.scenario.model_copy(update={"faults": specs, "fault_generators": [], "mitigations": mitigations,
                                              "seed": engine.seed})


class Repository:
    def __init__(self, url: str = "sqlite:///infrasim.db"):
        kwargs: dict = {}
        if url in ("sqlite://", "sqlite:///:memory:"):
            kwargs = {"connect_args": {"check_same_thread": False}, "poolclass": StaticPool}
        else:
            kwargs = {"connect_args": {"check_same_thread": False}}
        self.engine = create_engine(url, **kwargs)
        Base.metadata.create_all(self.engine)
        self._add_missing_columns()
        self._session = sessionmaker(self.engine, expire_on_commit=False)

    def _add_missing_columns(self) -> None:
        """Lightweight migration: databases created by older versions lack the newer metric columns."""
        have = {c["name"] for c in inspect(self.engine).get_columns("metric_samples")}
        wanted = {"utilization_pct": "0", "retry_factor": "1", "capacity_scale": "1"}
        with self.engine.begin() as conn:
            for col, default in wanted.items():
                if col not in have:
                    conn.execute(text(f"ALTER TABLE metric_samples ADD COLUMN {col} FLOAT NOT NULL DEFAULT {default}"))

    def session(self) -> Session:
        return self._session()

    # -- scenarios -----------------------------------------------------------
    def save_scenario(self, sc: ScenarioDefinition) -> int:
        with self.session() as s, s.begin():
            row = s.scalar(select(ScenarioRow).where(ScenarioRow.name == sc.name))
            if row is None:
                row = ScenarioRow(name=sc.name)
                s.add(row)
            row.description, row.definition = sc.description, json.loads(sc.model_dump_json())
            s.flush()
            return row.id

    def get_scenario(self, name: str) -> ScenarioDefinition | None:
        with self.session() as s:
            row = s.scalar(select(ScenarioRow).where(ScenarioRow.name == name))
            return ScenarioDefinition.model_validate(row.definition) if row else None

    def list_scenarios(self) -> list[ScenarioDefinition]:
        with self.session() as s:
            return [ScenarioDefinition.model_validate(r.definition) for r in s.scalars(select(ScenarioRow).order_by(ScenarioRow.name))]

    def delete_scenario(self, name: str) -> bool:
        with self.session() as s, s.begin():
            return s.execute(delete(ScenarioRow).where(ScenarioRow.name == name)).rowcount > 0

    # -- runs ----------------------------------------------------------------
    def save_run(self, engine: SimulationEngine) -> int:
        snap = scenario_snapshot(engine)
        with self.session() as s, s.begin():
            run = RunRow(scenario_name=snap.name, seed=engine.seed, status=engine.status.value, sim_time=engine.now,
                         tick_s=engine.tick_s, checksum=checksum_of(engine), definition=json.loads(snap.model_dump_json()),
                         summary=[i.as_dict() for i in service_impacts(engine)])
            s.add(run)
            s.flush()
            s.execute(MetricRow.__table__.insert(), [
                {"run_id": run.id, "ts": sm.ts, "component_id": sm.component_id, "cpu_pct": sm.cpu_pct,
                 "memory_pct": sm.memory_pct, "disk_pct": sm.disk_pct, "network_mbps": sm.network_mbps,
                 "latency_ms": sm.latency_ms, "throughput_rps": sm.throughput_rps, "response_ms": sm.response_ms,
                 "error_pct": sm.error_pct, "impairment": sm.impairment, "status": sm.status.value,
                 "utilization_pct": sm.utilization_pct, "retry_factor": sm.retry_factor,
                 "capacity_scale": sm.capacity_scale}
                for tk in engine.history for sm in tk.samples.values()])
            if engine.log.events:
                s.execute(EventRow.__table__.insert(), [
                    {"run_id": run.id, "seq": e.seq, "ts": e.ts, "severity": int(e.severity), "type": e.type.value,
                     "source": e.source, "message": e.message, "components": e.components, "fault_id": e.fault_id}
                    for e in engine.log.events])
            return run.id

    def list_runs(self) -> list[RunRow]:
        with self.session() as s:
            return list(s.scalars(select(RunRow).order_by(RunRow.id.desc())))

    def get_run(self, run_id: int) -> RunRow | None:
        with self.session() as s:
            return s.get(RunRow, run_id)

    def delete_run(self, run_id: int) -> bool:
        with self.session() as s, s.begin():
            s.execute(delete(MetricRow).where(MetricRow.run_id == run_id))
            s.execute(delete(EventRow).where(EventRow.run_id == run_id))
            return s.execute(delete(RunRow).where(RunRow.id == run_id)).rowcount > 0

    def run_metrics(self, run_id: int, component_id: str) -> list[MetricRow]:
        with self.session() as s:
            return list(s.scalars(select(MetricRow).where(MetricRow.run_id == run_id, MetricRow.component_id == component_id)
                                  .order_by(MetricRow.ts)))

    def run_events(self, run_id: int) -> list[Event]:
        with self.session() as s:
            rows = s.scalars(select(EventRow).where(EventRow.run_id == run_id).order_by(EventRow.seq))
            return [Event(seq=r.seq, ts=r.ts, severity=Severity(r.severity), type=EventType(r.type), source=r.source,
                          message=r.message, components=r.components, fault_id=r.fault_id) for r in rows]

    # -- report schedules and generated reports ---------------------------------
    def save_schedule(self, name: str, definition: dict, enabled: bool, next_run_at: datetime | None) -> None:
        with self.session() as s, s.begin():
            row = s.scalar(select(ScheduleRow).where(ScheduleRow.name == name))
            if row is None:
                row = ScheduleRow(name=name, run_count=0)
                s.add(row)
            row.definition, row.enabled, row.next_run_at = definition, enabled, next_run_at

    def get_schedule(self, name: str) -> ScheduleRow | None:
        with self.session() as s:
            return s.scalar(select(ScheduleRow).where(ScheduleRow.name == name))

    def list_schedules(self) -> list[ScheduleRow]:
        with self.session() as s:
            return list(s.scalars(select(ScheduleRow).order_by(ScheduleRow.name)))

    def update_schedule(self, name: str, **fields) -> None:
        with self.session() as s, s.begin():
            row = s.scalar(select(ScheduleRow).where(ScheduleRow.name == name))
            if row is not None:
                for k, v in fields.items():
                    setattr(row, k, v)

    def delete_schedule(self, name: str) -> bool:
        with self.session() as s, s.begin():
            s.execute(delete(ReportRow).where(ReportRow.schedule_name == name))
            return s.execute(delete(ScheduleRow).where(ScheduleRow.name == name)).rowcount > 0

    def add_report(self, schedule_name: str, fmt: str, filename: str, run_ids: list[int], content: bytes) -> int:
        with self.session() as s, s.begin():
            row = ReportRow(schedule_name=schedule_name, fmt=fmt, filename=filename, run_ids=run_ids, size=len(content), content=content)
            s.add(row)
            s.flush()
            return row.id

    def list_reports(self, schedule_name: str | None = None) -> list[ReportRow]:
        """Newest first; the (large) content column is not loaded - use get_report for that."""
        with self.session() as s:
            q = select(ReportRow).options(defer(ReportRow.content)).order_by(ReportRow.id.desc())
            if schedule_name:
                q = q.where(ReportRow.schedule_name == schedule_name)
            return list(s.scalars(q))

    def get_report(self, report_id: int) -> ReportRow | None:
        with self.session() as s:
            return s.get(ReportRow, report_id)

    def prune_reports(self, schedule_name: str, keep: int) -> list[int]:
        """Drop all but the newest `keep` reports (and runs only they referenced); returns deleted run ids."""
        reports = self.list_reports(schedule_name)
        old, kept = reports[keep:], reports[:keep]
        if not old:
            return []
        with self.session() as s, s.begin():
            s.execute(delete(ReportRow).where(ReportRow.id.in_([r.id for r in old])))
        live = {rid for r in kept for rid in r.run_ids}
        gone = sorted({rid for r in old for rid in r.run_ids} - live)
        for rid in gone:
            self.delete_run(rid)
        return gone

    def replay(self, run_id: int) -> tuple[SimulationEngine, bool]:
        """Re-execute a stored run to completion; returns (engine, identical-to-original)."""
        run = self.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        sc = ScenarioDefinition.model_validate(run.definition)
        eng = SimulationEngine(sc, seed=run.seed)
        steps = round(run.sim_time / run.tick_s)
        eng.step(steps)
        return eng, checksum_of(eng) == run.checksum
