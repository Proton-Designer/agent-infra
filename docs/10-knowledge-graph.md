# System 1: Brain Graph (pointer knowledge graph over Google Drive)

Status: design, ready to build. Evidence lives in `research/research-kg.md`; source numbers like [KG-12] refer to that file's Sources list.

## 1. What it is, in one paragraph

All durable knowledge lives in Google Drive as Markdown notes in one folder tree (the "brain" folder). A Neo4j graph on the Mac Mini mirrors only the *shape* of that knowledge: one node per note, edges for links and typed relations, tags, folders, and a short summary plus an embedding of title/summary/tags. The graph never stores note bodies. An indexer keeps the graph in sync with Drive. A small MCP server ("brain-mcp") lets any agent search and traverse the graph and get back Drive file IDs; the agent then reads the content from Drive (through its own Drive connector, or through brain-mcp's pass-through `read_note`, which streams from Drive and never caches).

Design rule: **the graph is derived data**. Deleting Neo4j entirely must lose nothing; `brain rebuild` recreates it from Drive.

## 2. Components

| Component | What it does | Runs as | Tech |
|---|---|---|---|
| Neo4j Community 2026.10.x | Stores nodes, edges, pointers, full-text and vector indexes | OrbStack container | Official `neo4j` image, ARM64 [KG-1][KG-2] |
| `brain-indexer` | Initial crawl + poll Drive Changes API, parse notes, upsert graph | Container (or launchd) | Python 3.12, `google-api-python-client`, `neo4j` driver, `python-frontmatter` |
| `brain-mcp` | MCP server with graph query tools; returns pointers | Container, Streamable HTTP on :8710 | Python MCP SDK (FastMCP) |
| Ollama (optional, phase 3) | Local embeddings for semantic search | Native macOS app/brew (uses Metal; containers on macOS don't get the GPU) | `nomic-embed-text` (274 MB, 768-d) or `embeddinggemma-2:270m` [KG-86][KG-90] |
| Obsidian (optional) | Human browsing/editing of the same notes | MacBook, via Drive for desktop in **Mirror** mode | Not needed on the Mini [KG-62] |

```
 Google Drive (brain folder: *.md, source of truth)
        |  changes.list every 30-60 s (drive.readonly)
        v
 brain-indexer ---- parse frontmatter + [[wikilinks]] ---> Neo4j (pointers only)
        |                                                      ^
        | posts "note created/updated" events (optional)       | Cypher (read-only)
        v                                                      |
 agent-hub #brain-updates room                           brain-mcp (:8710/mcp)
                                                               ^
                                       agents (Claude Code, Duet, ChatGPT...) via MCP
                                       then read content from Drive by file ID
```

## 3. Note format (the contract between humans, agents and the indexer)

Notes are UTF-8 Markdown files ending in `.md` anywhere under the brain root folder. One note per entity (person, company, project, decision, meeting, concept...). File name = title (Drive allows duplicates; the indexer warns on duplicate titles).

```markdown
---
type: project            # person | company | project | area | decision | meeting | concept | source | task
title: MyHomeBase        # optional; defaults to file name without .md
aliases: [MHB, myhomebasesolutions.com]
tags: [startup, priority]
summary: Home-services startup; cofounded; main priority.   # <= 300 chars, used as the pointer summary
status: active           # free text
owner: "[[Ayman]]"
relations:               # typed edges; values are wikilinks or lists of them
  part_of: "[[Ventures]]"
  works_with: ["[[Kareem]]", "[[Henry]]"]
  depends_on: []
created: 2026-11-20
---

Body text. Links like [[Neo4j]], [[Kareem|my cofounder]], [[AI Agency#Niches]] become LINKS_TO edges.
```

Rules for the parser:
- Frontmatter is optional. Without it: type = `note`, title = file name, summary = first non-heading paragraph truncated to 280 chars (`summary_source = "auto"`).
- `[[Target]]`, `[[Target|label]]`, `[[Target#Heading]]` all link to `Target`. Ignore links inside fenced code blocks.
- Resolution: case-insensitive match on title, then on aliases, within the brain folder. No match → create/attach a `:Stub {name}` node so dangling links stay visible. When a note with that title/alias appears later, merge the stub's incoming edges onto it and delete the stub.
- `relations` keys map to a **whitelist** of relationship types (see schema). Unknown keys become `:RELATES {kind: "<key>"}` so nobody can inject arbitrary relationship types.
- Google-native Docs/Sheets inside the folder are indexed as `:Note` nodes with `mime_type`, title and folder only (no link parsing) in v1. Phase 3 may export Docs as text to parse links.
- Files over 1 MB: index metadata only, log a warning.

Ship a `templates/note-template.md` matching this spec, and a short `BRAIN-CONVENTIONS.md` that Ayman can drop into the brain folder so every agent that writes notes follows the same format.

## 4. Graph schema (Neo4j)

Nodes:

| Label | Key | Properties |
|---|---|---|
| `:Note` | `drive_id` (unique) | `title, slug, type, aliases[], tags[], summary, summary_source, status, path, folder_id, mime_type, web_url, modified_time, md5, size, created, embedding (LIST<FLOAT> 768), indexed_at, parse_error` |
| `:Folder` | `drive_id` (unique) | `name, path` |
| `:Tag` | `name` (unique, lowercased) | |
| `:Stub` | `name` (unique, lowercased) | `first_seen` |
| `:IndexerRun` | `id` | `started_at, finished_at, changes, errors` (for the dashboard/health) |

Relationships:

| Type | From → To | Source |
|---|---|---|
| `LINKS_TO {count}` | Note → Note/Stub | body wikilinks |
| `PART_OF`, `WORKS_WITH`, `WORKS_AT`, `OWNS`, `DEPENDS_ON`, `DECIDED_IN`, `ABOUT`, `RELATED_TO`, `OWNER` | Note → Note/Stub | `relations:` / `owner:` frontmatter, whitelisted |
| `RELATES {kind}` | Note → Note/Stub | non-whitelisted `relations:` keys |
| `HAS_TAG` | Note → Tag | `tags` |
| `IN_FOLDER` | Note/Folder → Folder | Drive `parents` |
| `SUGGESTED_LINK {score, method, created}` | Note → Note | optional similarity pass (phase 3); never asserted as fact, shown for review |

Constraints and indexes (create idempotently at startup):

```cypher
CREATE CONSTRAINT note_id IF NOT EXISTS FOR (n:Note) REQUIRE n.drive_id IS UNIQUE;
CREATE CONSTRAINT folder_id IF NOT EXISTS FOR (f:Folder) REQUIRE f.drive_id IS UNIQUE;
CREATE CONSTRAINT tag_name IF NOT EXISTS FOR (t:Tag) REQUIRE t.name IS UNIQUE;
CREATE CONSTRAINT stub_name IF NOT EXISTS FOR (s:Stub) REQUIRE s.name IS UNIQUE;
CREATE INDEX note_title IF NOT EXISTS FOR (n:Note) ON (n.title);
CREATE FULLTEXT INDEX note_text IF NOT EXISTS FOR (n:Note) ON EACH [n.title, n.summary, n.aliases_text, n.tags_text];
// phase 3, Community supports vector indexes on LIST<FLOAT> properties [KG-19]
CREATE VECTOR INDEX note_vec IF NOT EXISTS FOR (n:Note) ON (n.embedding)
  OPTIONS { indexConfig: { `vector.dimensions`: 768, `vector.similarity_function`: 'cosine' } };
```

(`aliases_text`/`tags_text` are space-joined copies because full-text indexes want strings.)

## 5. Indexer

Auth: an OAuth **Desktop app** client in a personal Google Cloud project, loopback redirect + PKCE [KG-50]. Scope `drive.readonly` (needed to read note bodies for links; `drive.file` cannot see an existing folder) [KG-49]. **Set the consent screen to "In production"** under the personal-use exception, otherwise refresh tokens die after 7 days in "Testing" [KG-52][KG-54]. Store the refresh token in the macOS Keychain or a `0600` file mounted as a Docker secret, never in the repo. Alternative with no refresh token: a service account with the brain folder shared to it read-only [KG-56]; note it then sees only shared items.

Loop:
1. **Bootstrap** (first run or `rebuild`): `changes.getStartPageToken` first (so nothing is missed), then recursive crawl of the brain root (`'<folder>' in parents and trashed=false`, folders first, paginate). Build the folder-ID cache. Parse and upsert every note. Save the token.
2. **Poll** every 45 s (configurable 30-60): `changes.list(pageToken, pageSize=1000, includeRemoved=true, fields=...)` until `newStartPageToken`; persist the token only after the batch commits [KG-43][KG-44].
3. For each change: if folder → update folder cache (moves can move whole subtrees in or out). If file: walk `parents` up via cache (and `files.get` for unknown parents) to decide "inside brain?". Inside + not trashed + `.md` → if `md5Checksum` unchanged, skip; else download (`files.get alt=media`), parse, upsert in one transaction. Outside/trashed/removed → `DETACH DELETE` the node (incoming links turn into stubs).
4. After each batch: resolve stubs, update `:IndexerRun`, optionally POST an event to the hub (`#brain-updates`: "note X updated by <lastModifyingUser>"), and queue embeddings.
5. Errors: exponential backoff on 403 `userRateLimitExceeded`/429/5xx [KG-48]; a single bad file records `parse_error` on its node and never blocks the batch. If the token is invalid (rare), fall back to a full rebuild.

Push notifications (`changes.watch`) are **not** used in v1: they need a public HTTPS endpoint and renewal at most weekly, and polling every 45 s costs almost nothing against quota [KG-46][KG-48]. Phase 3 may add watch as a "poll now" doorbell.

State: a small SQLite `indexer.db` (page token, folder cache, md5 per file) on a Docker volume. Losing it only forces a rebuild.

Upsert pattern (one transaction per note): MERGE note by `drive_id`, SET properties, delete its old outgoing `LINKS_TO`/relation/`HAS_TAG` edges, recreate from the parsed note. This keeps edges exact without diffing.

## 6. brain-mcp tool spec

Transport: Streamable HTTP at `http://mini:8710/mcp` (spec 2025-11-25 / 2026-07-28; no SSE) [KG-73][KG-74]. Auth: `Authorization: Bearer <agent token>` validated against the agent hub's token registry (one identity system for both services; see `docs/30-shared-platform.md`). Scopes: `brain:read`, `brain:read_content`, `brain:admin`.

Every result item is a **pointer**: `{drive_id, title, type, summary, tags, path, web_url, modified_time}` plus tool-specific fields. Results are capped (default 20, max 100).

| Tool | Args | Returns | Scope |
|---|---|---|---|
| `search_notes` | `query`, `k=10`, `type?`, `tags?[]`, `mode=hybrid\|text\|vector` | pointers + `score` | read |
| `get_note` | `drive_id` or `title` | pointer + counts of in/out links + tags + relations (names only) | read |
| `neighbors` | `drive_id`, `depth=1` (max 3), `rel_types?[]`, `direction=both`, `limit=50` | nodes + edges (`{from, to, type}`) | read |
| `backlinks` | `drive_id` | notes linking to it | read |
| `path_between` | `a`, `b`, `max_depth=4` | shortest path(s) as node/edge lists | read |
| `list_notes` | `type?`, `tag?`, `folder?`, `modified_since?`, `limit` | pointers | read |
| `list_tags` / `list_types` | | names + counts | read |
| `recent_changes` | `since` (ISO) | pointers ordered by `modified_time` | read |
| `unresolved_links` | `limit` | stubs + who links to them (a to-do list of missing notes) | read |
| `read_note` | `drive_id` | the Markdown body fetched live from Drive (not stored), wrapped as untrusted content | read_content |
| `graph_stats` | | counts, last indexer run, lag | read |
| `cypher_read` | `query`, `params` | rows (read-only transaction, 5 s timeout, 500 rows) | admin |
| `request_reindex` | `drive_id?` | queued | admin |

No tool writes notes. Agents create or edit notes in Drive with their own Drive access; the indexer picks it up within a minute. This keeps one write path and makes the graph impossible to corrupt through MCP.

Hybrid search (borrowed from Graphiti's pattern [KG-26]): run full-text (Lucene) and vector queries, merge with reciprocal-rank fusion, then optionally boost notes within 1 hop of the top hit. Without Ollama (phases 1-2) `mode=hybrid` silently means text.

Optionally also run the official `neo4j/mcp` server with `NEO4J_MCP_READ_ONLY=true` for ad-hoc Cypher by trusted local sessions only [KG-40][KG-65].

## 7. Deployment on the Mac Mini

- Neo4j container: `neo4j:2026.10` (pin the exact patch), ports bound to `127.0.0.1` only (7474 browser, 7687 Bolt). Reach the browser from the MacBook through Tailscale Serve or an SSH tunnel, never a public port.
- Memory: `NEO4J_server_memory_heap_initial__size=512m`, `NEO4J_server_memory_heap_max__size=512m`, `NEO4J_server_memory_pagecache_size=512m`, `NEO4J_server_jvm_additional=-XX:+ExitOnOutOfMemoryError`, container `mem_limit: 1536m` [KG-12][KG-13]. Host install on the Mini (Homebrew, LaunchAgent com.agent-infra.neo4j, 2026-11-26): heap 256m/256m, pagecache 64m in `$(brew --prefix neo4j)/libexec/conf/neo4j.conf` (the graph is ~7 MB; 512m/512m cost ~0.94 GB resident on a 16 GB machine). `NEO4J_PLUGINS=["apoc"]` (needed by the official MCP server).
- Volumes: `neo4j-data`, `neo4j-logs`, `indexer-state`.
- Health: indexer exposes `GET /healthz` (last successful poll < 5 min); brain-mcp `GET /healthz` (Neo4j reachable).
- Shared compose file and networking: `docs/30-shared-platform.md`.

## 8. Resource budget (Brain only)

| Piece | RAM | Confidence |
|---|---|---|
| Neo4j (512m heap + 512m page cache, small graph) | 0.5-1.0 GB RSS, about 0.4 GB floor even when empty | Inferred from official defaults + user measurement [KG-12][KG-15] |
| brain-indexer (Python, idle between polls) | 60-120 MB | Inferred |
| brain-mcp (Python) | 60-120 MB | Inferred |
| Ollama + embedding model (only while embedding; unloads when idle) | 0.3-0.8 GB | Verified model sizes [KG-86][KG-90] |
| Disk: 20k notes | well under 200 MB graph + about 61 MB of vectors | Inferred [KG §7] |

## 9. Failure modes

| Failure | Effect | Handling |
|---|---|---|
| Mini offline / Neo4j down | brain-mcp errors; agents can still use Drive directly | Tool returns a clear "graph unavailable, search Drive directly" message; launchd/compose restart policy |
| Refresh token revoked/expired | Index goes stale silently | Indexer health turns red; hub posts to `#ops` and ntfy pings Ayman; re-run `brain auth` |
| Note moved out of folder / trashed | Node must disappear | Handled via parents walk + `removed/trashed`; incoming links become stubs |
| Duplicate titles | Ambiguous wikilinks | Link to the most recently modified; record `ambiguous_link` warning; `unresolved_links` lists them |
| Broken YAML | Note partly indexed | Index as untyped note, set `parse_error`, continue |
| Drive quota / 429 | Delay | Backoff; quotas are far above personal use [KG-48] |
| Graph corrupted or schema change | Wrong answers | `brain rebuild` (drop + recrawl); budget minutes, not hours, at this scale (inferred) |
| Prompt injection inside a note | An agent reading the note is told to do something | `read_note` wraps content as untrusted data; see `docs/50-security.md` |

## 10. Backup

The real backup is Drive itself (Drive has version history). Neo4j is rebuildable. Optional weekly job: stop Neo4j, `neo4j-admin database dump neo4j --to-stdout`, start Neo4j, upload the `.dump` to a `backups/` folder in Drive (Community has no online backup) [KG-8][KG-9]. Keep `indexer.db` out of backups; a lost token only triggers a rebuild.

## 11. Explicitly out of scope for v1

LLM entity extraction (Graphiti/GraphRAG/LightRAG/Cognee all copy content into their own stores, which breaks the pointers-only rule [KG §6]); writing notes through MCP; multi-user access; AuraDB as a primary store (pauses after 72 h without writes, deleted after 30 days paused [KG-36][KG-38]).
