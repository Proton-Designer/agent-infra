"""FastAPI app factory. Routers from other lanes are included here."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from hub.config import Settings, get_settings
from hub.logging import configure_logging

log = logging.getLogger("hub")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level)
        # Startup stubs: db open + migrations (eng2), reaper/presence tasks (delivery).
        log.info("hub starting", extra={"host": settings.host, "port": settings.port})
        yield
        # Shutdown stubs: cancel background tasks, close db.
        log.info("hub stopped")

    app = FastAPI(title="Agent Hub", lifespan=lifespan)
    app.state.settings = settings

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


def _default_app() -> FastAPI:
    return create_app()


app = _default_app()
