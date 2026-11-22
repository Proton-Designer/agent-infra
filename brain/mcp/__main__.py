"""Run brain-mcp: `uv run python -m brain.mcp` (127.0.0.1:8710, Streamable HTTP at /mcp)."""

from __future__ import annotations

import httpx
import uvicorn
from neo4j import AsyncGraphDatabase

from brain.mcp.app import create_app
from brain.mcp.auth import HubAuth
from brain.mcp.config import BrainSettings
from brain.mcp.reader import Neo4jReader
from brain.mcp.source import NotConfiguredSource


def build() -> object:
    s = BrainSettings()
    driver = AsyncGraphDatabase.driver(
        s.neo4j_uri, auth=(s.neo4j_user, s.neo4j_password.get_secret_value())
    )
    auth = HubAuth(
        httpx.AsyncClient(base_url=s.hub_url, timeout=5), s.service_token.get_secret_value()
    )
    # TODO(NU-3): pass brain.drive.GoogleDrive here once `brain auth` has run; until then
    # read_note answers "Drive is not configured".
    return create_app(
        Neo4jReader(driver, s.neo4j_database),
        NotConfiguredSource(),
        auth,
        allowed_hosts=s.mcp_allowed_hosts,
    )


if __name__ == "__main__":
    settings = BrainSettings()
    uvicorn.run(build(), host=settings.host, port=settings.port)  # type: ignore[arg-type]
