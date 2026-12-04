"""Application state: scenario catalogue, the single active simulation, and persistence."""
from __future__ import annotations

import threading

from ..engine.runner import SimulationRunner
from ..engine.simulation import SimulationEngine
from ..persistence.db import Repository
from ..scenarios.library import builtin_scenarios
from ..scenarios.models import ScenarioDefinition
from ..schedules import ReportScheduler


class AppState:
    def __init__(self, db_url: str = "sqlite:///infrasim.db", default_scenario: str = "db-primary-outage"):
        self.repo = Repository(db_url)
        for sc in builtin_scenarios().values():
            if self.repo.get_scenario(sc.name) is None:
                self.repo.save_scenario(sc)
        self.scheduler = ReportScheduler(self.repo)
        self._lock = threading.Lock()
        self.runner: SimulationRunner | None = None
        self.load(default_scenario)

    @property
    def engine(self) -> SimulationEngine:
        return self.runner.engine

    def load(self, name: str, seed: int | None = None) -> SimulationEngine:
        sc = self.repo.get_scenario(name)
        if sc is None:
            raise KeyError(name)
        return self.load_definition(sc, seed)

    def load_definition(self, sc: ScenarioDefinition, seed: int | None = None) -> SimulationEngine:
        with self._lock:
            if self.runner:
                self.runner.stop()
            self.runner = SimulationRunner(SimulationEngine(sc, seed))
            return self.runner.engine

    def shutdown(self) -> None:
        self.scheduler.stop()
        if self.runner:
            self.runner.stop()
