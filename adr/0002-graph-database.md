# ADR 0002: Neo4j Community Edition, self-hosted on the Mac Mini

Status: Accepted (2026-11-20)

## Context
A pointer graph of thousands to tens of thousands of notes; 1-3 hop queries, backlinks, tag filters, later vector search. Must coexist with other services on a 16 GB Mini. Ayman has used Neo4j before and wants a visual map.

## Decision
Neo4j Community 2026.10.x (official ARM64 image), 512m heap + 512m page cache, container limit 1.5 GB, bound to localhost [KG-1][KG-12].

## Alternatives considered
| Option | Why not (now) |
|---|---|
| Postgres + Apache AGE / pgvector | Lighter and one fewer engine, but no Browser/Bloom map, no official Neo4j MCP server; good fallback if RAM gets tight [KG-32][KG-34] |
| SQLite + recursive CTEs + sqlite-vec | Zero ops; fine at this scale; loses the map and Cypher. Fallback for a minimal build |
| Memgraph | In-memory, fast, Neo4j-compatible; licence BSL (unverified) and whole graph in RAM [KG-21][KG-22] |
| FalkorDB | SSPL, in-RAM, Redis-based [KG-25] |
| Kuzu | Archived Oct 2025 (Apple acquisition) [KG-28][KG-30] |
| AuraDB Free | Pauses after 72 h without writes, deleted after 30 days paused, no automatic backups [KG-36][KG-38] |

## Consequences
+ Cypher, Browser/Bloom visual map, vector + full-text indexes in Community [KG-19], official MCP server [KG-40], ecosystem support.
- JVM floor of ~0.4 GB even when empty [KG-15]; Community has no online backup (offline dump only), which is fine because the graph is rebuildable.
