# ADR 0007: Python 3.12 for all services

Status: Proposed (2026-11-20). Swap to TypeScript if Ayman prefers; nothing else in the design depends on it.

## Decision
Python 3.12 managed with `uv`: FastAPI + uvicorn (hub), official `mcp` Python SDK (FastMCP) for both MCP servers, `neo4j` driver, `google-api-python-client`, `python-frontmatter`, `sqlite3`/`aiosqlite`, HTMX for the dashboard, pytest.

## Alternatives
- **Bun + Hono + TypeScript MCP SDK**: fast, one language with any web dashboard work; equally valid. Pick by preference.
- **Go** (official Neo4j MCP is Go): smallest footprint, slower to iterate for a solo dev.

## Why Python
Best-documented Google API client, first-party Neo4j driver, mature MCP SDK, and the same language for indexer, MCP servers and hub keeps one toolchain.
