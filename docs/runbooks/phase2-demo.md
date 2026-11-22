# Runbook: Phase 2 Done-when demo (the Drive brain as a graph)

**Done when** (docs/60-build-plan.md): editing a note in Drive shows up in `search_notes` within
about a minute; `neighbors` on a project returns its people; Neo4j Browser (over the tailnet)
shows the map.

Two ways to run it. **Path A (native, no Docker)** is what the Mini uses today (NU-2). **Path B
(compose)** is the same stack in containers once Docker is installed. The commands below were
checked against the real code on 2026-11-22: hub, brain-mcp and Neo4j 2026.10.2 (brew) with a
seeded graph on alternate ports (a public token saw only its own domain, a bad token got 401).
What could **not** be checked without Ayman is the Google part (NU-3, NU-7): everything that
touches Drive is verified only against the fake Drive in the test suite.

## 0. Prerequisites (each is a NEEDS-USER step)

| Needs | Step | Where |
|---|---|---|
| Neo4j | `brew install neo4j` + password file (done on the Mini) **or** Docker (NU-2) | `NEEDS-USER.md` NU-2 |
| Google OAuth client | Desktop-app client JSON at `~/.config/agent-infra/google-oauth-client.json`, consent screen **In production** | NU-3 |
| Google consent | `scripts/brain-dev.sh auth` (browser) | NU-7 |
| The brain folder's Drive id | the long id in the folder's URL → `BRAIN_ROOT_FOLDER_ID` in `.env` | NU-3 |
| Tailscale | for the MacBook / Browser steps | NU-1 |

`.env` (repo root, gitignored, `chmod 600`; see `.env.example`):

```
BRAIN_ROOT_FOLDER_ID=<drive id>
BRAIN_NEO4J_PASSWORD_FILE=~/.config/agent-infra/neo4j-password
BRAIN_HUB_URL=http://127.0.0.1:8700          # optional: #brain-updates counts + #ops alerts
BRAIN_HUB_TOKEN_FILE=~/.config/agent-infra/brain-indexer-hub-token   # 0600
```

## 1. Path A: native

### 1.1 Neo4j

```bash
brew services start neo4j            # loopback 7687 (bolt) and 7474 (browser) only
scripts/brain-dev.sh neo4j           # → "neo4j reachable at bolt://127.0.0.1:7687"
```

### 1.2 Hub identities (hub already running: `scripts/hub-dev.sh`)

The brain has its own hub agent (so brain-mcp can validate client tokens) and every reader is a
hub agent whose **scopes decide which domains it sees**. Each command prints the token **once**:

```bash
H="uv run python -m hub"
$H agent create brain-svc   --kind sdk_worker --tier local --scopes auth:introspect
$H agent create brain-indexer --kind sdk_worker --tier local --scopes hub:read,hub:send   # for events
$H agent create alice  --kind claude_code --tier local  --scopes hub:read,brain:read,brain:read_content
$H agent create chatgpt --kind chatgpt   --tier public --scopes hub:read,brain:read:business
```

Put the `brain-svc` token in `BRAIN_SERVICE_TOKEN_FILE` (a `0600` file, e.g.
`~/.config/agent-infra/brain-service-token`) and the `brain-indexer` token in
`BRAIN_HUB_TOKEN_FILE`. Keep the others in the Keychain (as in the Phase 1 runbook).
Scope rules: `brain:read` (plain) sees every domain **only for local/owner agents**; public and
external agents see only the prefixes they hold (`brain:read:business` = `business` and
`business/...`, never `businessx`); `brain:read_content` (or `brain:read_content:<domain>`) is
needed for `read_note`.

### 1.3 Google consent (needs Ayman)

```bash
scripts/brain-dev.sh auth            # opens the browser; scope drive.readonly only
scripts/brain-dev.sh auth --check    # "credentials OK (drive.readonly)"
```

### 1.4 First crawl, then the two services

```bash
scripts/brain-dev.sh rebuild         # drops the graph + indexer state, crawls Drive
scripts/brain-dev.sh status          # notes_indexed, page_token set
scripts/brain-dev.sh run             # terminal 1: indexer loop, /healthz on 127.0.0.1:8711
BRAIN_SERVICE_TOKEN_FILE=~/.config/agent-infra/brain-service-token \
  BRAIN_NEO4J_PASSWORD="$(cat ~/.config/agent-infra/neo4j-password)" \
  scripts/brain-dev.sh mcp           # terminal 2: brain-mcp on 127.0.0.1:8710 (/mcp, /healthz)
```

Health: `curl -s 127.0.0.1:8711/healthz` (200 only if a poll succeeded in the last 5 minutes),
`curl -s 127.0.0.1:8710/healthz`.

`read_note` reads Drive live with the same credentials as the indexer (service account key first,
then the OAuth token); without either it says "Drive is not configured". Search, neighbors and the
other pointer tools never need Drive.

### Google credentials: a service account (preferred, no consent screen, nothing expires)
1. In the Google Cloud project: enable the Drive API; create a service account; create a JSON key.
2. Save it as `~/.config/agent-infra/google-service-account.json` with `chmod 600` (or
   `BRAIN_GOOGLE_SA_KEY_FILE=<path>`). It must be a regular file owned by you (symlinks and loose
   modes are refused). Scope is `drive.readonly` only.
3. **Share the brain folder with the service account's email** (`...@<project>.iam.gserviceaccount.com`,
   Viewer): a service account sees ONLY items shared with it, so without this the indexer finds nothing.
4. `scripts/brain-dev.sh auth --check` prints which credentials are in use and the service account email.
The OAuth path (`brain auth`) stays as an option and is used only when no non-empty service account key file exists.

## 2. Path B: compose (after NU-2)

```bash
mkdir -p secrets && chmod 700 secrets
install -m 600 ~/.config/agent-infra/brain-service-token        secrets/brain-service-token
install -m 600 ~/.config/agent-infra/brain-indexer-hub-token    secrets/brain-indexer-hub-token
# Google credentials as FILES (containers cannot reach the Keychain). Preferred: the service account key
install -m 600 ~/.config/agent-infra/google-service-account.json secrets/brain-google-sa.json
: > secrets/brain-google-token.json        # unused placeholder (compose needs the file to exist)
# OAuth option instead: BRAIN_TOKEN_FILE=$PWD/secrets/brain-google-token.json scripts/brain-dev.sh auth
#   (then leave secrets/brain-google-sa.json EMPTY: an empty key file means "not used")
chmod 600 secrets/brain-google-*.json
echo "NEO4J_PASSWORD=$(openssl rand -base64 24 | tr -d '/+=')" >> .env     # then edit BRAIN_ROOT_FOLDER_ID
docker compose config -q && docker compose up -d --build
docker compose ps        # neo4j, brain-indexer, brain-mcp, hub: all "healthy"
```

Same ports (loopback only), the indexer's `/healthz` stays inside its container (the
healthcheck uses it), and `docker compose logs brain-indexer` shows the structured logs.
Memory: Neo4j 1536 MB cap (512 MB heap + 512 MB page cache), indexer and brain-mcp 256 MB each.

## 3. The Done-when checks

Use a **local** token (sees everything) for 3.1-3.3. `BRAIN_TOKEN` is read from the environment only.

```bash
export BRAIN_TOKEN='<alice token>'
```

### 3.1 Edit a note in Drive → search within about a minute

```bash
uv run python scripts/brain_demo.py watch "<a word from a note>" --timeout 120
# in Drive: edit that note's summary/title, save. Expected: "PASS: change visible after NNs" (≤ ~60 s)
```

The indexer polls Drive every 45 s (`BRAIN_POLL_INTERVAL_S`), so expect 0-45 s plus indexing.
Not seeing it? `brain-dev.sh status` (page token moving?), `curl 127.0.0.1:8711/healthz`, indexer log.

### 3.2 `neighbors` on a project returns its people

```bash
uv run python scripts/brain_demo.py neighbors "MyHomeBase"
# MyHomeBase (business/myhomebase)
#   - Note  Kareem        ← people linked from the project note (and notes linking back)
#   - Stub  Henry         ← a [[Henry]] link with no note yet: shown as an unresolved stub
```

`scripts/brain_demo.py get "<title>"` shows the pointer (title, summary, tags, path, web_url) and
relation names. `read <drive_id>` fetches the Markdown live from Drive (never stored).

### 3.3 Neo4j Browser over the tailnet

Neo4j listens on loopback only. Two ways in from the MacBook:

```bash
# (a) SSH tunnel (nothing exposed): then open http://localhost:7474, connect bolt://localhost:7687
ssh -L 7474:127.0.0.1:7474 -L 7687:127.0.0.1:7687 <mini>
# (b) Tailscale Serve [I: verify flags with `tailscale serve --help` when NU-1 is done]
tailscale serve --bg --https=7474 http://127.0.0.1:7474
tailscale serve --bg --tcp=7687 tcp://127.0.0.1:7687      # the Browser connects to bolt from your browser
```

Log in as `neo4j` with the password file's contents. Try: `MATCH (n:Note) RETURN n LIMIT 25`.
(Never `tailscale funnel`: it is public.)

## 4. Checks that matter for privacy

Run these once after the first crawl (with a restricted token such as `chatgpt` above):

```bash
BRAIN_TOKEN='<chatgpt token>' uv run python scripts/brain_demo.py stats     # only the notes in its domains
BRAIN_TOKEN='<chatgpt token>' uv run python scripts/brain_demo.py search "<a title from another area>"   # nothing
```

* A note with `visibility: private` in its frontmatter, or anything under a top-level `_Private/`
  folder, is **never indexed** (no node, title, summary, embedding, or folder node), and is deleted
  if it was indexed before. Edit a note to add the flag, wait one poll: `search` stops finding it.
* `#brain-updates` shows counts only ("indexer: 3 created, 2 updated, 1 deleted"): no titles or paths.
* Indexer logs contain drive ids and error classes only.
* Revoke a reader (`uv run python -m hub agent revoke chatgpt`): brain-mcp refuses its token at
  once when the hub can reach it (`HUB_BRAIN_MCP_URL` + `HUB_BRAIN_SERVICE_TOKEN_FILE`), and within 60 s
  otherwise (introspection cache).

## 5. Known limits (accepted)

* **Index lag**: up to ~45 s behind Drive. `read_note` re-checks Drive live and refuses a note that
  became private, was trashed, or moved to another folder since the last index run.
* **Ancestor-folder renames**: `read_note` compares only the note's direct parent folder, so renaming
  or moving an *ancestor* folder (for example an area folder renamed to `_Private`) is caught at the
  next index run (≤ 45 s), not instantly.
* **Domains come from folder names** (first two levels, slugified: `R&D` → `r-d`). Renaming a folder
  changes who can read what is in it. Declared `domain:` frontmatter can only narrow, never widen.
* **Not found = unknown**: the index lags Drive; check Drive when it matters.
* Google-native Docs/Sheets are indexed by title/folder only; notes over 1 MB by metadata only.
* Embeddings / vector search: not enabled (phase 3); `mode=hybrid` means text.

## 6. Operations

| Situation | What to do |
|---|---|
| Graph looks wrong / schema change | `scripts/brain-dev.sh rebuild` (derived data: Drive is the source) |
| Lost `indexer.db` | nothing special: the next start rebuilds (graph cleared, full crawl) |
| `#ops`: "Google credentials were rejected" | `scripts/brain-dev.sh auth` (token revoked or the consent screen is back in "Testing": publish it) |
| `#ops`: "polling is failing" | `curl 127.0.0.1:8711/healthz` for the error class; Neo4j up? Drive quota? |
| Rotate the brain service token | `uv run python -m hub token rotate brain-svc`, update its file, restart brain-mcp |
| Wipe credentials | `scripts/brain-dev.sh auth --forget` |

Evidence to record when you run it: `docker compose ps` (or the two `/healthz` outputs), the
`watch` PASS line, the `neighbors` output, and a Neo4j Browser screenshot.
