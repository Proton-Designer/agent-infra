# ADR 0001: The graph stores pointers, not content

Status: Accepted (2026-11-20)

## Context
Ayman wants one knowledge base all his agents share, with data in Google Drive (5 TB, cheap, already used) and a relationship layer on top, without aggregating data onto a machine.

## Decision
Neo4j holds nodes, edges, tags, folders, a short summary (<= 300 chars) and an embedding of title/summary/tags per note, keyed by Drive file ID. Note bodies are never stored. Content is read from Drive on demand. The graph is fully rebuildable from Drive.

## Alternatives considered
- **Copy content into the graph / a RAG store** (LightRAG, Cognee, GraphRAG): richer search, but duplicates data, creates a second source of truth, and makes the Mini a data store [KG §6]. Rejected.
- **LLM entity extraction** (Graphiti, GraphRAG): finds implicit relations, but costs tokens on every write and asserts facts nobody wrote. Notes are already structured with explicit links. Deferred to an optional, review-only `SUGGESTED_LINK` pass.
- **No graph, just Drive search**: zero infra, but no relationships, backlinks, paths or map.

## Consequences
+ Losing the Mini loses nothing. + Small, fast graph. + One write path (Drive).
- Search quality depends on titles/summaries/tags being good: the note template matters.
- Agents need a second hop (Drive) for content; `read_note` pass-through covers agents without a Drive connector.
