"""FastAPI app factory. Routers from other lanes are included here."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from hub.agents.router import router as agents_router
from hub.auth.limiter import make_limiter
from hub.auth.router import router as auth_router
from hub.config import Settings, get_settings
from hub.db.conn import Database
from hub.db.migrate import migrate, seed
from hub.delivery.inbox import router as inbox_router
from hub.delivery.notify import Notifier
from hub.delivery.tasks import router as tasks_router
from hub.limits.api import router as limits_router
from hub.logging import configure_logging
from hub.messages.api import router as messages_router
from hub.rooms.api import router as rooms_router

log = logging.getLogger("hub")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level)
        if settings.db_path != ":memory:":
            Path(settings.db_path).parent.mkdir(parents=True, exist_ok=True)
        db = await Database.open(settings.db_path)
        await migrate(db)
        await seed(db)
        app.state.db = db
        # Startup stubs: reaper/presence tasks (delivery).
        log.info("hub starting", extra={"host": settings.host, "port": settings.port})
        try:
            yield
        finally:
            # Shutdown stubs: cancel background tasks.
            await db.close()
            log.info("hub stopped")

    app = FastAPI(title="Agent Hub", lifespan=lifespan)
    app.state.settings = settings
    app.state.notifier = Notifier()
    app.state.auth_limiter = make_limiter()
    app.include_router(auth_router)
    app.include_router(agents_router)
    app.include_router(rooms_router, prefix="/v1")
    app.include_router(messages_router, prefix="/v1")
    app.include_router(limits_router, prefix="/v1")
    app.include_router(inbox_router)
    app.include_router(tasks_router)
    # Other lanes: add include_router lines here (ask eng1/lead).

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


def _default_app() -> FastAPI:
    return create_app()


app = _default_app()
