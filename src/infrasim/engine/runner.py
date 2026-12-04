"""Real-time pacing for a SimulationEngine: start / pause / resume / speed in a worker thread."""
from __future__ import annotations

import threading
import time

from .simulation import SimStatus, SimulationEngine


class SimulationRunner:
    def __init__(self, engine: SimulationEngine):
        self.engine = engine
        self._run = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        e = self.engine
        if e.status is SimStatus.COMPLETED:
            return
        e.status = SimStatus.RUNNING
        self._run.set()
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="infrasim-runner", daemon=True)
            self._thread.start()

    resume = start

    def pause(self) -> None:
        self._run.clear()
        if self.engine.status is SimStatus.RUNNING:
            self.engine.status = SimStatus.PAUSED

    def set_speed(self, speed: float) -> None:
        if speed <= 0:
            raise ValueError("speed must be positive")
        self.engine.speed = speed

    def stop(self) -> None:
        self._stop.set()
        self._run.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)

    def reset(self, seed: int | None = None) -> None:
        self.pause()
        self.engine.reset(seed)

    def _loop(self) -> None:
        e = self.engine
        while not self._stop.is_set():
            self._run.wait(0.2)
            if not self._run.is_set() or self._stop.is_set():
                continue
            if e.status is SimStatus.COMPLETED:
                self._run.clear()
                continue
            e.step(1)
            time.sleep(max(0.0005, e.tick_s / e.speed))
