# Research: Pointer Knowledge Graph over Google Drive, hosted on a Mac Mini

Researched 2026-11-20. Every factual claim carries a source number (see "Sources" at the end) and a tag:
- **VERIFIED**: read on an official or primary page (vendor docs, spec, official repo, registry).
- **INFERRED**: my reasoning, a secondary source, or a user report. Treat as a sensible default you still need to check.

Target design under review: markdown notes (one per entity, `[[wikilinks]]` + YAML frontmatter) stay in Google Drive. A graph DB on an always-on 16 GB Apple Silicon Mac Mini holds only nodes, edges and pointers (Drive file ID, title, short summary, tags, maybe an embedding). An indexer follows Drive changes and updates the graph. An MCP server answers graph queries with Drive file IDs, and agents then fetch the content from Drive themselves. An inter-agent messaging server runs on the same Mini.

---

## 1. Neo4j Community Edition on Apple Silicon

**Image and architecture**
- The official Docker images have supported ARM64 since Neo4j 4.4.0, and they are published on Docker Hub. **VERIFIED** [1]
- Docker Hub's official image covers both Community and Enterprise. Community tags have no suffix (e.g. `neo4j:2026.10.2`), and Enterprise tags end in `-enterprise`. **VERIFIED** [2]
- Neo4j moved to calendar versioning in 2025. The docs offer "2026.10 (Current)", "5.26 (LTS)" and "4.4". The current example tag is `2026.10.2`. **VERIFIED** [2][3]
- For hardware, the system requirements list "ARM64 (such as Apple Silicon)". For personal use and development they give 2 GB RAM minimum and 16 GB recommended, and for on-prem servers 8 GB minimum. **VERIFIED** [4]
- There is also a native install: `brew install neo4j` installs Community Edition as a Homebrew service (`brew services start neo4j`) and needs JDK 21. Java 25 is supported from 2025.10. **VERIFIED** [5] A native install avoids the cost of a Linux VM, but Docker or OrbStack is easier to reproduce and isolate. **INFERRED**

**License and Community limits**
- Community Edition is open source under GPLv3. Using it as a backend for your own (even closed-source) app is fine. **VERIFIED** [6][7]
- Community is "suitable for single-instance deployments". These are Enterprise-only: clustering, **online** backup and restore, multiple user databases beyond `system` + default, composite databases, RBAC/LDAP, and Prometheus metrics endpoints. **VERIFIED** [7][8]
- Community does have offline import, store copy and **offline dump**. **VERIFIED** [7]

**Backup in Community**
- `neo4j-admin database dump` / `load` work on all editions, but on Community the DBMS must be **offline**. The command writes a single `<db>.dump` archive and can stream to stdout. `neo4j-admin database backup` (online, full or differential) is Enterprise-only. **VERIFIED** [8][9][10]
- Dumps do not include users and roles. **VERIFIED** [9]
- What this means for you: a nightly job that stops the container for a few seconds, dumps, restarts and copies the `.dump` into Drive works fine. Better still, the graph can be rebuilt entirely from Drive, so the real "backup" is the markdown itself. **INFERRED**

**Memory settings**
- Heap: `server.memory.heap.initial_size` and `server.memory.heap.max_size`. Neo4j recommends setting both to the same value to avoid full-GC pauses. Page cache: `server.memory.pagecache.size`. **VERIFIED** [11]
- Docker env-var mapping: add the prefix `NEO4J_`, turn `.` into `_`, and turn `_` into `__`. So use `NEO4J_server_memory_heap_initial__size`, `NEO4J_server_memory_heap_max__size` and `NEO4J_server_memory_pagecache_size`. **VERIFIED** [12][13]
- The Docker image defaults are very small (`pagecache=512M`, `heap_max=512M`) so that several containers can share a host. **VERIFIED** [12]
- `neo4j-admin server memory-recommendation --memory=16g --docker` proposes heap 5g/5g and page cache 7g for a host dedicated to Neo4j. That is not your situation. **VERIFIED** [13]
- Vector (Lucene) index files are cached by the OS filesystem cache, not the Neo4j page cache, so leave RAM free outside the JVM. **VERIFIED** [14]
- **Realistic footprint for a pointer graph under 200k nodes:** one user measured an empty Community DB idling at about 330–380 MiB of non-reclaimable memory (docker stats about 410–460 MiB), with only about 115–147 MiB of that being heap. Lowering heap or page cache did not lower the floor, because it is fixed JVM overhead. **INFERRED (user report on official repo)** [15]
- Suggested settings for this project: heap 512m–768m (initial = max), page cache 256m–512m, plus `NEO4J_server_jvm_additional=-XX:+ExitOnOutOfMemoryError` (the setting Neo4j's own recommender prints [13]), and a container memory limit of about 1.5 GB. Expect roughly 0.5–1 GB RSS in steady use. 200k small nodes with pointer properties should take well under 200 MB on disk. **INFERRED**
- If you run it in Docker on macOS, OrbStack allocates VM memory on demand and releases it (v1.7.0 added dynamic memory). Docker Desktop's VM does not release memory. **VERIFIED (vendor)** [16] Third-party benchmarks put OrbStack's idle RAM at about 150–300 MB against several GB for Docker Desktop. **INFERRED** [17] OrbStack needs a paid licence for commercial use. **INFERRED** [18]

---

## 2. Alternatives, and whether Neo4j is overkill

| Option | Model | Memory profile | License | Status / notes |
|---|---|---|---|---|
| **Neo4j CE** | Disk-based, JVM, Cypher, Bolt | About 400 MB floor, about 0.5–1 GB tuned (see §1) | GPLv3 [6] | Best tooling: Browser/Bloom, official MCP server, vector + full-text indexes in CE [19][20] |
| **Memgraph** | In-memory C++, Cypher over Bolt (Neo4j drivers work) | Storage ≈ 204 B/vertex + 154 B/edge, plus about 75 MB baseline [21]. 200k nodes + 400k edges ≈ 100 MB plus properties | BSL 1.1 + enterprise licence **INFERRED** [22] | Community includes vector search, replication, MAGE [23]. The whole dataset lives in RAM [24] |
| **FalkorDB** | Redis module, sparse matrices (GraphBLAS), openCypher | All data in RAM [25] | SSPLv1 [25] | Fast. Graphiti and Cognee support it [26][27]. A tiny graph is no problem |
| **Kuzu** | Embedded, columnar, Cypher | In-process | MIT | **Archived 10 Oct 2025.** PyPI marks it "no longer receiving any updates" [28][29]. Apple agreed to acquire Kùzu Inc. in Oct 2025 [30]. Forks exist ("bighorn" [31]; Cognee now ships "Ladybug" [27]). **Do not adopt.** |
| **Apache AGE** | Postgres extension, openCypher inside SQL | Normal Postgres | Apache-2.0 [32] | Supports PG 11–18 [33]. Graph data lives in normal tables, so Postgres backups apply |
| **Postgres + pgvector** (+ recursive CTEs) | Relational `notes` + `links` tables | Postgres takes about 50–150 MB idle **INFERRED** | PostgreSQL / pgvector OSS [34] | pgvector has HNSW and IVFFlat, up to 2,000 dims for `vector` [34] |
| **SQLite** (+ recursive CTE, sqlite-vec/FTS5) | Single file | A few MB | Public domain | Zero ops. Fine for 1–3-hop queries over thousands of notes **INFERRED** |

**Neo4j AuraDB Free (the cloud option)**
- 200,000 nodes, 400,000 relationships, 1 GB storage, one free instance, no credit card. **VERIFIED** [35][36] (A marketing page still says 50k/175k. The docs and support KB say 200k/400k [37].)
- Pauses after **72 hours with no write queries**, and reads don't count as activity. If it stays paused for **30 days it is deleted** permanently. You cannot pause it manually. It has no automatic backups, only one on-demand snapshot. **VERIFIED** [36][38][39]
- What this means for you: AuraDB Free works as a mirror or for experiments. As the primary store you would need a weekly "heartbeat" write and your own exports. Your Drive-indexer design writes on every note change, which mostly keeps it alive, but a quiet stretch could still pause it. **INFERRED**

**Is Neo4j overkill?** For a pointer graph of a few thousand to tens of thousands of notes, the graph work is light: 1–3 hop neighbourhoods, backlinks, tag filters and similarity search. Postgres or SQLite with recursive CTEs handles that easily, and a published 2026 comparison found SQL won at small scale in its own test. **INFERRED** [22] Neo4j still earns its place here because (a) the official MCP server and Labs memory server [40][41] let agents query with Cypher directly, (b) Neo4j Browser and Bloom give you the visual "map" you asked for, (c) CE includes vector and full-text indexes [19], and (d) LightRAG, Graphiti and Cognee all accept Neo4j as a backend [26][27][42]. It costs about 0.5–1 GB of RAM on a 16 GB machine, which is affordable. **INFERRED**

---

## 3. Google Drive API for change tracking

**Changes feed**
- `changes.getStartPageToken` gets a cursor. Then you call `changes.list(pageToken=…)`, follow `nextPageToken`, and store `newStartPageToken` for the next poll. Page tokens don't expire. **VERIFIED** [43][44][45]
- `changes.list` takes `pageSize` up to 1000, plus `includeRemoved`, `restrictToMyDrive` and `includeItemsFromAllDrives`. **VERIFIED** [44]
- **Push:** `changes.watch` registers a `web_hook` channel. Google sends an **HTTPS** POST to your address, the notification body is empty, and the details are in `X-Goog-*` headers, so you must still call `changes.list`. `changes.watch` needs a `pageToken`. **VERIFIED** [43][46]
- Channel lifetime: max **604,800 s (1 week) for `changes`** and 86,400 s (1 day) for `files`. The default is 3,600 s. Channels don't renew themselves, so you create a new one before expiry. **VERIFIED** [46]
- **There is no folder-scoped watch.** `changes` covers the user's whole Drive. You filter changes yourself by checking whether the file sits under the business-brain folder. The `parents` query term only matches **direct** children, and the Drive API has no recursive descendant query, so the client must walk the tree. **VERIFIED** [47]
- What this means for you: keep a cached set of folder IDs inside the brain (built once with a recursive `'<id>' in parents and trashed=false` crawl). For each change, walk `file.parents` upward until you hit the brain root or the Drive root. Handle moves out of the folder, trashing (`file.trashed`) and `removed=true` by deleting the node. **INFERRED**
- **Push vs poll on a home Mini:** push needs a public HTTPS endpoint, e.g. a Cloudflare Tunnel or Tailscale Funnel, plus weekly renewal. Polling `changes.list` every 30–60 s with a saved token is simpler, costs very little quota, and still reacts within a minute. Recommendation: poll first, and add push later only as a wake-up signal that triggers the same poll. **INFERRED**

**Quotas**
- Per project per minute: 1,000,000 quota units. Per user per project per minute: 325,000. Per project per day: 1 TB of egress. A 403 `userRateLimitExceeded` or 429 means retry with exponential backoff. These limits were revised on 1 May 2026, and new projects get the new quotas. There is also a daily billing threshold of 400M units per project, and Google says billing details will come later with 90 days' notice. **VERIFIED** [48] A personal indexer won't come close. **INFERRED**

**Scopes**
- `drive.file` is non-sensitive and recommended, but it only sees files the app created or that the user picked through Picker. It **cannot** see an existing folder tree. **VERIFIED** [49]
- `drive.readonly`, `drive.metadata.readonly`, `drive.metadata` and `drive` are all **restricted** scopes. **VERIFIED** [49]
- What this means for you: the indexer needs `drive.readonly`, or `drive.metadata.readonly` plus content reads for summaries and links. If it only needs metadata and never parses wikilinks, `drive.metadata.readonly` is enough, but parsing `[[links]]` needs file content, so plan on `drive.readonly`. **INFERRED**

**OAuth for a personal Gmail account**
- Use a "Desktop app" OAuth client with the loopback-IP redirect (`http://127.0.0.1:<port>`) and PKCE. This flow is still supported for Desktop clients. **VERIFIED** [50][51]
- **Confirmed:** a project with an External consent screen in **"Testing"** status gets refresh tokens that **expire after 7 days**, unless the only scopes are openid, email and profile. Refresh tokens also die after 6 months unused, and there is a cap of 100 live refresh tokens per account per client. **VERIFIED** [52][53]
- How to avoid the 7-day expiry: set the app to **"In production"** without verification. Google's "personal use" exception (fewer than 100 users, all known to you) allows this. You click through an "unverified app" warning once, and the 100-user cap applies. **VERIFIED** [54][55][53] Production refresh tokens don't carry the 7-day limit. **INFERRED from [52]**
- **Service accounts:** they are separate identities and see nothing until something is shared with them. Sharing a My Drive folder with the service-account email gives **read** access. Writes fail because service accounts have no storage quota and cannot own files, and personal Gmail accounts can't create shared drives. **VERIFIED** [56][57] (The read-works/write-fails detail for personal-Drive folders comes from a third-party doc. **INFERRED** [58]) A read-only service account shared on the brain folder is a valid alternative that avoids refresh tokens entirely, but `changes.list` then lists the service account's view of shared items. **INFERRED**

---

## 4. Google Drive for desktop on macOS

- **Stream:** files live in the cloud and download on access. On macOS 12.1+ streaming uses Apple's File Provider, and files appear under `~/Library/CloudStorage/GoogleDrive-<account>/My Drive`. **VERIFIED** [59][60] (The exact path is quoted from Google's admin docs by a secondary source. **INFERRED** [61])
- **Mirror:** a full local copy that is always available offline and uses local disk. Only My Drive can be mirrored. Shared drives can only be streamed. **VERIFIED** [60]
- **Obsidian:** Obsidian's help says Google Drive sync isn't officially supported and recommends marking vault files "Available offline". **VERIFIED** [62] Practitioners report streamed vaults cause blank notes, missed links and plugin-config races. They recommend Mirror mode, or Stream with the vault folder set to "Available offline". Drive resolves conflicts by creating `Note (1).md` duplicates rather than merging. **INFERRED** [63][64]
- **Indexer reading the local folder instead of the API:**
  - Pros: no OAuth or restricted-scope setup, filesystem events with instant reaction, reads with no API latency. **INFERRED**
  - Cons: you lose stable **Drive file IDs** (paths change on rename or move; the IDs are the whole point of "pointers"); it depends on the Drive for desktop app being signed in and healthy on the Mini; streamed files may need hydrating (download on read); FSEvents on File Provider volumes can be less reliable than on a normal disk; Google-native Docs/Sheets appear as `.gdoc` stubs. **INFERRED**
  - Hybrid recommendation: use the **Changes API as the source of truth** for IDs and change events, and optionally read content from a **mirrored** local copy for speed. Or skip Drive for desktop on the Mini and fetch content with `files.get?alt=media`. **INFERRED**

---

## 5. MCP servers and transports

**Neo4j**
- **Official Neo4j MCP server** (`github.com/neo4j/mcp`, Go). Tools: `get-schema`, `read-cypher` (read-only, enforced via EXPLAIN query-type classification), `write-cypher` (disabled when `NEO4J_MCP_READ_ONLY=true`), `list-gds-procedures`. Supports stdio and HTTP. Requires APOC. Installs with `pip install neo4j-mcp-server` or brew. **VERIFIED** [40][65][66]
- v2.0.0 (28 Oct 2026) moved the HTTP endpoint to `/db/{databaseName}/mcp` and takes the Neo4j URI per request via the `X-Neo4j-MCP-URI` header. v2.1.1 (Nov 2026) returns 401 with `WWW-Authenticate` on bad Basic or Bearer credentials. **VERIFIED** [67]
- **Neo4j Labs servers** (`neo4j-contrib/mcp-neo4j`): `mcp-neo4j-cypher`, `mcp-neo4j-memory` (entities, observations, relations; tools such as `search_nodes`, `create_entities`, `create_relations`), `mcp-neo4j-cloud-aura-api`, `mcp-neo4j-data-modeling`. They support stdio, SSE and Streamable HTTP, with no SLA. **VERIFIED** [41][68]
- Recommendation: write your own **thin domain MCP server** with tools like `find_notes`, `neighbors(id, depth)`, `backlinks`, `semantic_search` and `get_pointer`, each returning `{drive_file_id, title, summary, tags, path}`. Raw Cypher-writing tools let agents corrupt the index. Expose the official server in **read-only mode** for ad-hoc questions. **INFERRED**

**Google Drive**
- Google now runs **official remote MCP servers** for Workspace, including Drive at `https://drivemcp.googleapis.com/mcp/v1` over Streamable HTTP with OAuth 2.0. Tools: `search_files`, `read_file_content`, `download_file_content`, `get_file_metadata`, `list_recent_files`, `create_file`, `copy_file`, `get_file_permissions`. It is in **Developer Preview** and needs enrolment. **VERIFIED** [69][70][71]
- The old reference `gdrive` server lives in `modelcontextprotocol/servers-archived` and is unmaintained. **VERIFIED** [72]
- Many agents (Claude, ChatGPT and others) already have first-party Drive connectors. Given a file ID from the graph, they can read it themselves, which fits the "pointer only" design. **INFERRED**

**Transports and auth**
- Spec 2025-11-25 defines stdio and Streamable HTTP. **VERIFIED** [73] The newest revision is **2026-07-28**. It removed the GET stream endpoint and protocol-level sessions from Streamable HTTP. HTTP+SSE (2024-11-05) has been deprecated since 2025-03-26 and is now formally on a removal path. **VERIFIED** [74][75]
- Authorization is optional. HTTP transports **SHOULD** follow the OAuth 2.1-based spec: the server is a resource server, publishes RFC 9728 Protected Resource Metadata, and validates token audience (RFC 8707). stdio servers take credentials from the environment instead. In 2026-07-28, Dynamic Client Registration is deprecated in favour of Client ID Metadata Documents, and clients must validate `iss` (RFC 9207). **VERIFIED** [76][77][75]
- **Claude Code:** `claude mcp add --transport http <name> <url> --header "Authorization: Bearer …"`. `streamable-http` is accepted as an alias for `type: http`. SSE is deprecated. `.mcp.json` supports `${VAR}` expansion in URL and headers. Claude Code also runs browser OAuth via `/mcp` for servers that support it. **VERIFIED** [78]
- What this means for you: a home Mini reached over Tailscale (private tailnet) needs only a static bearer token in a header. Exposing it to the public internet (e.g. for ChatGPT or Claude.ai web connectors) calls for OAuth 2.1 per the spec, or at minimum a tunnel with access controls. **INFERRED**

---

## 6. Existing "graph over markdown" projects

- **Obsidian → Neo4j importers.** Small community scripts parse a vault's wikilinks into Neo4j, with optional Ollama summaries (e.g. `obsidian-to-kb/graph-builder`). They make good reference parsers but aren't production code. **VERIFIED (exists)** [79]
- **Graphiti (Zep).** A temporal knowledge graph built from LLM-extracted entities and facts. Bi-temporal edges, hybrid vector + BM25 + graph search, backends Neo4j, FalkorDB and Neptune, and it ships an MCP server. **VERIFIED** [26][80] Worth borrowing: its hybrid retrieval pattern, and the idea of validity timestamps on edges. Overkill here: LLM extraction on every write. Your notes are already structured entities with explicit links, so you don't need an LLM to find the graph. **INFERRED**
- **Microsoft GraphRAG.** Batch entity extraction, community detection and community summaries for "global" questions over a static corpus. Its repo warns that indexing can be expensive, and it is demonstration code with no official support. One 2026 comparison says it is in maintenance mode. **VERIFIED** [81] / **INFERRED** [82] Overkill.
- **LightRAG.** A lighter GraphRAG: KV + vector + graph + doc-status stores, recommended on Postgres, optionally Neo4j or Memgraph for the graph, with a web UI and API server. **VERIFIED** [42] Worth considering later if you want LLM-extracted implicit relationships on top of your explicit wikilinks, but it duplicates chunk content into its own stores, which goes against "pointers only". **INFERRED**
- **Cognee.** An agent-memory platform (remember, recall, improve). Graph backends include Ladybug (a Kuzu fork, default), Neo4j, FalkorDB, Memgraph and Neptune, and it runs with local Ollama models. **VERIFIED** [27][83] Same verdict as LightRAG: reusable ideas, but it also stores content.
- Bottom line: your deterministic parser (frontmatter + wikilinks → nodes and edges) is the core and should be hand-written, about 300 lines. Borrow hybrid-search ideas from Graphiti. Add an optional "suggested links" pass (LLM or embedding similarity) that writes `:SUGGESTED_LINK` edges for you to review, rather than auto-asserting facts. **INFERRED**

---

## 7. Hybrid search: vectors and embeddings

**Neo4j vectors**
- Vector indexes are in **both Community and Enterprise**. GA since 5.13. Community indexes embeddings stored as `LIST<FLOAT>` properties. The native `VECTOR` type (2025.10+) needs block format, which is Enterprise/Aura only. 2026.01 added multi-label indexes with filter properties and the Cypher `SEARCH` clause. 2026.07 added HFQ quantization. They are HNSW on Lucene. **VERIFIED** [19][20][84]
- Full-text indexes exist too, and Neo4j documents a hybrid full-text + vector pattern. **VERIFIED** [19][85]
- Pick `vector.dimensions` explicitly to match the model. **VERIFIED** [85]

**Local embeddings on Apple Silicon (Ollama)**
- `nomic-embed-text` v1.5: 137M params, 274 MB, 768 dims (Matryoshka, so it truncates down to 64), Apache-2.0. Ollama's default context is 2K, and the model supports 8K. **VERIFIED** [86] / **INFERRED** for MTEB figures [87]
- `embeddinggemma` (300M, 622 MB, 768 dims, MRL to 128, 2K context, Gemma licence, Ollama ≥ 0.11.10). Google says it runs in under 200 MB RAM when quantized. **VERIFIED** [88][89]
- `embeddinggemma-2` (Google DeepMind, Gemma 4-based, Apache-2.0, 768 dims, 8K context, text-only `270m` tag about 304–378 MB). **VERIFIED** [90] One independent CPU test showed it beating nomic-embed-text on retrieval quality (nDCG@10 0.908 vs 0.784), about 30% slower and using about 723 MiB vs about 287 MiB in llama.cpp. **INFERRED** [91]
- `qwen3-embedding:0.6b` (639 MB, up to 1024 dims, 32K context, Apache-2.0) is a stronger option for long notes. **INFERRED** [87][92]
- Memory cost: an Ollama embedding model takes roughly its download size (300 MB–1.3 GB) **while loaded**, and Ollama unloads idle models. 20k notes × 768 float32 ≈ 61 MB of vectors. **INFERRED**
- API embeddings (OpenAI, Voyage, Gemini) avoid local RAM but send note text to a third party and cost per token. Summaries and titles are short, so either works. Local fits the "data stays in Drive" philosophy best. **INFERRED**
- Design tip: embed `title + frontmatter summary + tags` (pointer-level text), not full bodies. That keeps the graph free of content, makes vectors cheap to recompute, and fits under 2K-token context limits. **INFERRED**

---

## Recommendations

1. **Graph store: Neo4j Community `2026.10.x` in OrbStack**, or `brew install neo4j` if you'd rather skip containers. Settings: `NEO4J_server_memory_heap_initial__size=512m`, `NEO4J_server_memory_heap_max__size=512m`, `NEO4J_server_memory_pagecache_size=512m`, `NEO4J_PLUGINS='["apoc"]'`, container limit 1.5 GB. Budget about 1 GB. Bind Bolt/HTTP to localhost or the Tailscale interface only.
   *Lighter fallback if RAM becomes tight:* Postgres + pgvector (+ Apache AGE if you want Cypher), which can also host the messaging server's tables. **Avoid Kuzu** (archived).
2. **Schema:** `(:Note {drive_id UNIQUE, title, type, path, summary, tags, modified, md5, embedding})`. Use typed edges from frontmatter (`:WORKS_ON`, `:PART_OF`, …) plus a generic `:LINKS_TO` from body wikilinks, and `:HAS_TAG` to `(:Tag)`. Create unresolved `[[links]]` as `(:Stub {name})` nodes so dangling references stay visible.
3. **Indexer (Python or TypeScript, launchd service):** OAuth Desktop client, **consent screen set to "In production"** (personal-use exception) to avoid the 7-day refresh-token expiry, scope `drive.readonly`. Do an initial recursive crawl of the brain folder. After that, **poll `changes.list` every 30–60 s** with a persisted token, filter by ancestor-folder cache, and idempotently upsert or delete by `drive_id` (skip when `md5Checksum` is unchanged). Add `changes.watch` plus a Cloudflare or Tailscale tunnel later only if you need sub-second reaction. Renew channels at less than 7 days.
4. **MCP:** a custom Streamable HTTP MCP server with domain tools that return Drive IDs, protected by a bearer token over Tailscale. Optionally run the official `neo4j/mcp` with `NEO4J_MCP_READ_ONLY=true` for ad-hoc Cypher. Agents fetch content through their own Drive connector or Google's Drive MCP (Developer Preview). Register it in Claude Code with `claude mcp add --transport http brain http://mini.tailnet:PORT/mcp --header "Authorization: Bearer ${BRAIN_TOKEN}"`.
5. **Search:** Neo4j full-text index on title/summary/tags, plus a vector index (768-d) on pointer-level text, embedded locally with `embeddinggemma-2:270m` or `nomic-embed-text` via Ollama. Combine both with a 1–2 hop graph expansion in one tool call.
6. **Obsidian:** optional. Use it on the laptop with Drive for desktop in **Mirror** mode, or Stream with the vault set to "Available offline". The Mini doesn't need Drive for desktop at all.
7. **Backups:** the graph is derived data, so keep a `rebuild-from-drive` command. Optionally do a weekly offline `neo4j-admin database dump` and upload it to Drive.
8. **RAM budget on the 16 GB Mini (INFERRED):** Neo4j about 1 GB, OrbStack VM overhead about 0.3 GB, Ollama embedding about 0.3–0.8 GB while active, indexer + MCP server about 0.2 GB, messaging server (e.g. Postgres/NATS/Redis) about 0.2–0.5 GB. Total about 2–3 GB, leaving more than 12 GB for macOS and everything else. Neo4j is not overkill at that price, given the tooling it brings, but it is optional.
9. **AuraDB Free** is not a good primary store (3-day pause, 30-day deletion, no automatic backups). At most, use it as a throwaway cloud mirror.

---

## Sources

1. https://github.com/neo4j/docker-neo4j
2. https://neo4j.com/docs/operations-manual/current/docker/introduction
3. https://neo4j.com/docs/operations-manual/2026.09/docker/introduction
4. https://neo4j.com/docs/operations-manual/current/installation/requirements
5. https://neo4j.com/docs/operations-manual/current/installation/osx
6. https://neo4j.com/licensing
7. https://neo4j.com/docs/operations-manual/current/introduction
8. https://neo4j.com/docs/operations-manual/2026.09/backup-restore/planning
9. https://neo4j.com/docs/operations-manual/current/backup-restore/offline-backup
10. https://neo4j.com/docs/operations-manual/2026.09/backup-restore/restore-dump
11. https://neo4j.com/docs/operations-manual/2026.09/performance/memory-configuration
12. https://neo4j.com/docs/operations-manual/2026.09/docker/configuration
13. https://neo4j.com/docs/operations-manual/2026.09/docker/operations
14. https://neo4j.com/docs/operations-manual/2026.07/performance/vector-index-memory-configuration
15. https://github.com/neo4j/neo4j/issues/14016
16. https://orbstack.dev/blog/dynamic-memory
17. https://www.buildmvpfast.com/blog/orbstack-vs-docker-desktop-mac-developer-2026
18. https://usedocker.com/vs/orbstack
19. https://neo4j.com/docs/cypher-manual/current/indexes/semantic-indexes/vector-indexes
20. https://neo4j.com/docs/cypher-manual/25/indexes/semantic-indexes/vector-indexes
21. https://memgraph.com/docs/fundamentals/storage-memory-usage
22. https://revisit.tech/blog/graph-databases-in-2026-revisit-neo4j-community-memgraph-and-apache-age-before-you-model-another-relationship-in-sql-joins/
23. https://memgraph.com/pricing
24. https://memgraph.com/docs/deployment/best-practices
25. http://docs.falkordb.com/design
26. https://help.getzep.com/graphiti/graphiti/overview
27. https://docs.cognee.ai/setup-configuration/graph-stores
28. https://github.com/kuzudb/kuzu
29. https://pypi.org/project/kuzu
30. https://uwaterloo.ca/computer-science/news/waterloo-based-graph-database-start-up-kuzu-acquired-apple
31. https://www.theregister.com/software/2025/10/14/kuzudb-graph-database-abandoned-community-mulls-options/1142229
32. https://age.apache.org/overview
33. https://github.com/apache/age
34. https://github.com/pgvector/pgvector
35. https://neo4j.com/docs/aura/quotas-and-limits
36. https://support.neo4j.com/s/article/16094506528787-Support-resources-and-FAQ-for-Aura-Free-Tier
37. https://neo4j.com/free-graph-database
38. https://support.neo4j.com/s/article/17480821630355--Aura-Instance-Access-Issues-Understanding-Pausing-Resuming-and-Auto-Delete-Policy
39. https://neo4j.com/docs/aura/managing-instances/instance-actions
40. https://github.com/neo4j/mcp
41. https://github.com/neo4j-contrib/mcp-neo4j
42. https://github.com/HKUDS/LightRAG
43. https://developers.google.com/workspace/drive/api/guides/manage-changes
44. https://developers.google.com/workspace/drive/api/reference/rest/v3/changes/list
45. https://developers.google.com/workspace/drive/api/reference/rest/v3/changes/getStartPageToken
46. https://developers.google.com/workspace/drive/api/guides/push
47. https://developers.google.com/drive/api/guides/search-files
48. https://developers.google.com/workspace/drive/api/guides/limits?view=full
49. https://developers.google.com/workspace/drive/api/guides/api-specific-auth
50. https://developers.google.com/identity/protocols/oauth2/native-app
51. https://developers.google.com/identity/protocols/oauth2/resources/loopback-migration
52. https://developers.google.com/identity/protocols/oauth2
53. https://developers.google.com/identity/protocols/oauth2/production-readiness/overview
54. https://support.google.com/cloud/answer/13464323?hl=en
55. https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification
56. https://developers.google.com/workspace/drive/api/guides/about-shareddrives?hl=en
57. https://kb.wisc.edu/googleapps/123425
58. https://mastra.ai/integrations/file-storage/google-drive
59. https://support.google.com/drive/answer/12178485?hl=en
60. https://support.google.com/drive/answer/13401938?hl=en
61. https://atriens.com/learn/google-drive-sync-choices-on-mac
62. https://obsidian.md/help/sync-notes
63. https://www.stephanmiller.com/obsidian-google-drive-sync
64. https://www.technobezz.com/how-to-sync-an-obsidian-vault-with-google-drive
65. https://neo4j.com/docs/mcp/current
66. https://neo4j.com/docs/mcp/current/quickstart
67. https://github.com/neo4j/mcp/releases
68. https://neo4j.com/developer/genai-ecosystem/model-context-protocol-mcp
69. https://developers.google.com/workspace/drive/api/guides/configure-mcp-server
70. https://developers.google.com/workspace/drive/api/reference/mcp
71. https://developers.google.com/workspace/guides/configure-mcp-servers
72. https://github.com/modelcontextprotocol/servers-archived/blob/main/src/gdrive/README.md
73. https://modelcontextprotocol.io/specification/2025-11-25/basic/transports
74. https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http
75. https://blog.modelcontextprotocol.io/posts/2026-07-28/
76. https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization
77. https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization/authorization-server-discovery
78. https://docs.claude.com/en/docs/claude-code/mcp
79. https://github.com/nngochai2/obsidian-to-kb/blob/main/graph-builder/README.md
80. https://www.getzep.com/platform/graphiti
81. https://github.com/microsoft/graphrag
82. https://www.statewave.ai/blog/cognee-alternatives
83. https://github.com/topoteretes/cognee
84. https://neo4j.com/docs/cypher-manual/5/indexes/search-indexes/vector-indexes/
85. https://neo4j.com/developer/genai-ecosystem/vector-search
86. https://ollama.com/library/nomic-embed-text
87. https://www.morphllm.com/ollama-embedding-models
88. https://ollama.com/library/embeddinggemma
89. https://developers.googleblog.com/en/introducing-embeddinggemma
90. https://ollama.com/library/embeddinggemma-2
91. https://www.bigiron.cc/guides/embeddinggemma-2-vs-nomic-embed-text-for-homelab-rag-on-a-cpu
92. https://www.bestfreewebresources.com/best-local-embedding-models-rag-2026
