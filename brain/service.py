"""Run the indexer as a service: poll loop + GET /healthz on 127.0.0.1:8711."""

from __future__ import annotations

import asyncio
import importlib
import logging
import signal
from typing import Any

import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from brain import proposals
from brain.alerts import Alerts
from brain.auth import AuthError, default_store, resolve_credentials
from brain.config import BrainSettings
from brain.drive import GoogleDrive
from brain.events import HubEvents
from brain.indexer import EventSink, Health, Indexer, IndexerError, NullEvents
from brain.state import IndexerState
from ops import beats

log = logging.getLogger("brain.service")


def create_health_app(health: Health) -> FastAPI:
    app = FastAPI(title="brain-indexer", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        report = health.report()
        return JSONResponse(report, status_code=200 if report["healthy"] else 503)

    return app


def token_store(settings: BrainSettings, *, explicit_file: bool | None = None) -> Any:
    import os

    explicit = bool(os.environ.get("BRAIN_TOKEN_FILE")) if explicit_file is None else explicit_file
    return default_store(
        settings.token_file,
        settings.keychain_service,
        settings.keychain_account,
        explicit_file=explicit,
    )


def open_drive(settings: BrainSettings) -> Any:
    """The read-only Drive client the indexer uses."""
    try:
        resolved = resolve_credentials(settings.google_sa_key_file, token_store(settings))
    except AuthError as e:
        raise IndexerError(str(e)) from e
    log.info("drive credentials", extra={"kind": resolved.kind})  # never the key or the email
    return GoogleDrive.from_credentials(resolved.creds, resolved.kind == "service_account")


def load_graph(settings: BrainSettings) -> Any:
    """Neo4jGraph from brain/graph.py (TASK-012), imported lazily so brain/ works without it."""
    try:
        mod = importlib.import_module("brain.graph")
    except ImportError as e:
        raise IndexerError("brain.graph is not available (TASK-012)") from e
    return mod.Neo4jGraph.connect(
        settings.neo4j_uri,
        settings.neo4j_user,
        settings.neo4j_secret(),
        embeddings_enabled=settings.embeddings == "ollama",
        strict=settings.indexer_v2,
        abstract=settings.abstract and settings.indexer_v2,
    )


async def build(settings: BrainSettings) -> tuple[Indexer, Any, IndexerState, EventSink, Any]:
    if not settings.root_folder_id:
        raise IndexerError("BRAIN_ROOT_FOLDER_ID is not set (the Drive ID of the brain folder)")
    drive = open_drive(settings)
    graph = load_graph(settings)
    state = await IndexerState.open(settings.state_path)
    events: EventSink = NullEvents()
    if settings.hub_url and settings.hub_token_file:
        events = HubEvents(
            settings.hub_url, settings.hub_token_file, changes=settings.report_changes
        )
    embed = None
    if settings.embeddings == "ollama":
        from brain.embed import EmbedStage, OllamaEmbedder

        embed = EmbedStage(graph, OllamaEmbedder(settings.ollama_url, settings.embed_model))
    indexer = Indexer(
        drive,
        graph,
        state,
        settings.root_folder_id,
        proposals_db=proposals.proposals_path(settings.state_path),
        poll_interval_s=settings.poll_interval_s,
        events=events,
        alerts=Alerts(events) if isinstance(events, HubEvents) else None,
        embed=embed,
        v2=settings.indexer_v2,
        abstract=settings.abstract,
        detectors=settings.detectors,
        usage_db=settings.usage_db,
        refill=settings.refill,
    )
    return indexer, graph, state, events, drive


async def serve(settings: BrainSettings, stop: asyncio.Event | None = None) -> None:
    """Indexer loop and health endpoint until `stop` is set (SIGTERM / SIGINT)."""
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    indexer, graph, state, events, _ = await build(settings)
    server = uvicorn.Server(
        uvicorn.Config(
            create_health_app(indexer.health),
            host=settings.healthz_host,
            port=settings.healthz_port,
            log_level="warning",
        )
    )
    beats.start(
        "brain-indexer", ["poll"]
    )  # phase 4: its address stays "alive" when the loop hangs; this does not
    nap = indexer.sleep

    async def after_a_try(seconds: float) -> None:
        beats.beat("brain-indexer", "poll")  # a try has ended, good or not
        await nap(seconds)

    indexer.sleep = after_a_try
    tasks = [asyncio.create_task(server.serve()), asyncio.create_task(indexer.run_forever(stop))]
    ended: list[BaseException | None] = []

    def loop_over(task: asyncio.Task[None]) -> None:
        if not stop.is_set():  # the loop is gone and the service would go on answering: end, and launchd starts it again
            ended.append(None if task.cancelled() else task.exception())
            stop.set()

    tasks[1].add_done_callback(loop_over)
    try:
        await stop.wait()
    finally:
        server.should_exit = True
        for t in tasks[1:]:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await state.close()
        await graph.close()
        if isinstance(events, HubEvents):
            await events.close()
    if ended:
        log.error(
            "the indexer's loop ended: %s", type(ended[0]).__name__ if ended[0] else "with no error"
        )
        raise SystemExit(70)
