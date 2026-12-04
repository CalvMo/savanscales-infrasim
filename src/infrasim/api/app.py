"""FastAPI application factory: REST API (/api) and HTMX dashboard (/)."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import rest, ui
from .state import AppState


def create_app(db_url: str = "sqlite:///infrasim.db", default_scenario: str = "db-primary-outage",
               scheduler: bool = True) -> FastAPI:
    state = AppState(db_url, default_scenario)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if scheduler:
            state.scheduler.start()
        yield
        state.shutdown()

    app = FastAPI(title="InfraSim", version="0.5.0", lifespan=lifespan)
    app.state.sim = state
    app.include_router(rest.router, prefix="/api")
    app.include_router(ui.router)
    return app
