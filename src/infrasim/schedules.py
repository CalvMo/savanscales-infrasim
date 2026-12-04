"""Scheduled report generation: periodically run scenarios headless, save the runs and store a comparison report."""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, Field, field_validator

from .comparison import MAX_RUNS, MIN_RUNS, ComparisonError
from .engine.simulation import SimulationEngine
from .persistence.db import Repository
from .report import FORMATS, build_report
from .scenarios.library import builtin_scenarios

log = logging.getLogger("infrasim.schedules")
MIN_INTERVAL_S = 1.0


class ScheduleError(ValueError):
    pass


class ReportSchedule(BaseModel):
    """Recurring job: run `scenarios` (first one is the reference), then publish a comparison report."""

    name: str = Field(pattern=r"^[A-Za-z0-9_.\-]+$", max_length=64)
    scenarios: list[str] = Field(min_length=MIN_RUNS, max_length=MAX_RUNS)
    interval_s: float = Field(3600, ge=MIN_INTERVAL_S)
    formats: list[str] = Field(default_factory=lambda: ["html"], min_length=1)
    component: str | None = None
    metric: str = "response_ms"
    keep: int = Field(10, ge=1, le=500, description="Reports retained per schedule; older ones (and their runs) are pruned")
    vary_seed: bool = Field(False, description="Add the execution count to each scenario's seed (fresh stochastic draws every run)")
    enabled: bool = True

    @field_validator("formats")
    @classmethod
    def _formats(cls, v: list[str]) -> list[str]:
        bad = [f for f in v if f not in FORMATS]
        if bad:
            raise ValueError(f"unknown format(s) {bad}; choose from {list(FORMATS)}")
        return list(dict.fromkeys(v))

    @field_validator("scenarios")
    @classmethod
    def _distinct(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("scenarios must be distinct")
        return v


def _utc(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


class ReportScheduler:
    def __init__(self, repo: Repository, poll_s: float = 5.0):
        self.repo, self.poll_s = repo, poll_s
        self._run_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- management ----------------------------------------------------------------
    def _check_scenarios(self, sched: ReportSchedule) -> None:
        known = set(builtin_scenarios()) | {s.name for s in self.repo.list_scenarios()}
        missing = [n for n in sched.scenarios if n not in known]
        if missing:
            raise ScheduleError(f"unknown scenario(s): {', '.join(missing)}")

    def upsert(self, sched: ReportSchedule, now: datetime | None = None) -> None:
        self._check_scenarios(sched)
        now = now or datetime.now(timezone.utc)
        self.repo.save_schedule(sched.name, sched.model_dump(mode="json"), sched.enabled,
                                now + timedelta(seconds=sched.interval_s) if sched.enabled else None)

    def set_enabled(self, name: str, enabled: bool, now: datetime | None = None) -> None:
        row = self.repo.get_schedule(name)
        if row is None:
            raise KeyError(name)
        now = now or datetime.now(timezone.utc)
        self.repo.update_schedule(name, enabled=enabled, definition={**row.definition, "enabled": enabled},
                                  next_run_at=now + timedelta(seconds=row.definition["interval_s"]) if enabled else None)

    # -- execution -----------------------------------------------------------------
    def run_now(self, name: str, now: datetime | None = None) -> list[int]:
        """Execute one schedule immediately; returns the ids of the generated reports."""
        row = self.repo.get_schedule(name)
        if row is None:
            raise KeyError(name)
        sched = ReportSchedule.model_validate(row.definition)
        now = now or datetime.now(timezone.utc)
        with self._run_lock:
            try:
                ids = self._execute(sched, row.run_count, now)
                err = ""
            except (ComparisonError, ScheduleError, KeyError, ValueError) as exc:
                ids, err = [], f"{type(exc).__name__}: {exc}"
                log.warning("schedule %s failed: %s", name, err)
            self.repo.update_schedule(name, last_run_at=now, last_error=err, run_count=row.run_count + 1,
                                      next_run_at=now + timedelta(seconds=sched.interval_s) if sched.enabled else None)
        if err:
            raise ScheduleError(err)
        return ids

    def _execute(self, sched: ReportSchedule, count: int, now: datetime) -> list[int]:
        self._check_scenarios(sched)
        run_ids = []
        for name in sched.scenarios:
            sc = self.repo.get_scenario(name) or builtin_scenarios()[name]
            eng = SimulationEngine(sc, sc.seed + count if sched.vary_seed else None)
            eng.run_to_completion()
            run_ids.append(self.repo.save_run(eng))
        stamp = now.strftime("%Y%m%d-%H%M%S")
        ids = []
        for fmt in sched.formats:
            content, _ = build_report(self.repo, run_ids, fmt, sched.component, sched.metric)
            data = content if isinstance(content, bytes) else content.encode("utf-8")
            ids.append(self.repo.add_report(sched.name, fmt, f"{sched.name}-{stamp}.{fmt}", run_ids, data))
        self.repo.prune_reports(sched.name, sched.keep * len(sched.formats))
        return ids

    def run_due(self, now: datetime | None = None) -> dict[str, list[int]]:
        """Execute every enabled schedule whose next_run_at has passed. Failures are recorded, not raised."""
        now = now or datetime.now(timezone.utc)
        done: dict[str, list[int]] = {}
        for row in self.repo.list_schedules():
            due = _utc(row.next_run_at)
            if row.enabled and due is not None and due <= now:
                try:
                    done[row.name] = self.run_now(row.name, now)
                except ScheduleError:
                    done[row.name] = []
        return done

    # -- background thread ---------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="infrasim-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_s):
            try:
                self.run_due()
            except Exception:  # keep the scheduler alive whatever a job does
                log.exception("scheduler tick failed")
