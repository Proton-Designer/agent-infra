"""Run brain-mcp: `uv run python -m brain.mcp` (127.0.0.1:8710, Streamable HTTP at /mcp)."""

from __future__ import annotations

import logging

import httpx
import uvicorn
from neo4j import AsyncGraphDatabase

from brain.mcp.app import create_app
from brain.mcp.auth import HubAuth
from brain.mcp.config import BrainMcpSettings
from brain.mcp.reader import Neo4jReader
from brain.mcp.source import NotConfiguredSource, NoteSource
from brain.proposals import proposals_path

log = logging.getLogger("brain.mcp")


def note_source(s: BrainMcpSettings) -> NoteSource:
    """read_note reads Drive LIVE (nothing is cached or stored). The service account key wins, then the
    OAuth token from `brain auth`; if neither is usable read_note says Drive is not configured."""
    from brain.auth import AuthError, resolve_credentials
    from brain.config import BrainSettings
    from brain.drive import GoogleDrive
    from brain.service import token_store

    try:
        base = BrainSettings(google_sa_key_file=s.google_sa_key_file)
        resolved = resolve_credentials(base.google_sa_key_file, token_store(base))
    except AuthError as e:
        log.warning("read_note Drive access not configured: %s", e)  # no secrets in AuthError text
        return NotConfiguredSource()
    log.info("read_note drive credentials", extra={"kind": resolved.kind})
    return GoogleDrive.from_credentials(resolved.creds)


def build() -> object:
    s = BrainMcpSettings()
    logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)  # no query-text warnings
    driver = AsyncGraphDatabase.driver(
        s.neo4j_uri,
        auth=(s.neo4j_user, s.neo4j_secret()),
        notifications_min_severity="OFF",
    )
    auth = HubAuth(httpx.AsyncClient(base_url=s.hub_url, timeout=5), s.service_secret())
    embedder = None
    if s.embeddings == "ollama":
        from brain.embed import OllamaEmbedder

        embedder = OllamaEmbedder(s.ollama_url, s.embed_model)
    return create_app(
        Neo4jReader(driver, s.neo4j_database, embedder, s.abstract_text),
        note_source(s),
        auth,
        allowed_hosts=s.mcp_allowed_hosts,
        budgets=s.budgets,
        usage_log=s.usage_log,
        usage_db=s.usage_db,
        search=s.search,
        ppr=s.ppr,
        index_tokens=s.index_max_tokens if s.index_note else None,
        state_path=s.state_path,
        admin_views=s.admin_views,
        company_answers=s.company_answers if s.company_link else None,
        eval_report=s.eval_report,
        proposals_db=proposals_path(s.state_path) if s.proposals else None,
    )


if __name__ == "__main__":
    settings = BrainMcpSettings()
    uvicorn.run(build(), host=settings.host, port=settings.port)  # type: ignore[arg-type]
