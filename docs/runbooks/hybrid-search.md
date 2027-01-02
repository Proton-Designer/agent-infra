# Runbook: hybrid search (Phase 5, TASK-027)

Off by default (`BRAIN_EMBEDDINGS=off`): then nothing here runs and `search_notes` is exactly the full-text search of
Phase 2. Needs a LOCAL Ollama (NEEDS-USER NU-12: `brew install ollama`, `ollama pull nomic-embed-text`).

## What is embedded, and where it goes
Only the note's **title, aliases, tags and its explicit frontmatter `summary`**: never the body (ADR 0001). An
auto-generated summary is the start of the body, so it is excluded too (`summary_source == "auto"` adds nothing).
The text goes to `BRAIN_OLLAMA_URL` (must be loopback; default `http://127.0.0.1:11434`) and nowhere else. The vector is
stored on the `:Note` node (`embedding`), with `embed_src` (hash of the embedded text) and `embed_done` (the hash the vector
was computed for): a note is re-embedded only when those fields change. The model and its dimensions are detected once
(a constant probe string, never note text), stored in a `:BrainMeta` node, and the cosine vector index `note_vec` is created
for them; switching `BRAIN_EMBED_MODEL` drops the index and the vectors and re-embeds. Ollama down = one log line per outage,
indexing continues, and the next batch catches up. Private notes are never indexed, so they are never embedded.

## Settings
`BRAIN_EMBEDDINGS=off|ollama` · `BRAIN_EMBED_MODEL` (nomic-embed-text, 768-d) · `BRAIN_OLLAMA_URL`. Set the same three on the
indexer AND on brain-mcp (brain-mcp embeds only the QUERY text, with a 5 s timeout; on failure `hybrid` silently falls
back to text, `mode=vector` answers 503).

## Turning embeddings on in production
1. `ollama pull nomic-embed-text` (or your `BRAIN_EMBED_MODEL`), then set `BRAIN_EMBEDDINGS=ollama` in `prod.env` (and the same on brain-mcp, which embeds the query: both read `prod.env`).
2. Stop the indexer, rebuild so every note gets a vector, start it again: `scripts/prod.sh stop brain-indexer --why "a rebuild" && scripts/prod.sh brain rebuild; scripts/prod.sh start brain-indexer` (`prod.sh brain rebuild` refuses while the indexer is running). Then `scripts/prod.sh restart brain-mcp`.
3. Without the rebuild the indexer still embeds notes as they change, but existing notes get no vector until they are touched.

## Search
`search_notes(mode=hybrid|text|vector)`: hybrid = full-text + vector, **reciprocal rank fusion** (k=60) over the two
rankings. The caller's domain/type/tag filters run INSIDE both queries before ranking, so a note the caller may not see
neither appears nor shifts anyone's rank (the vector index is asked for 500 neighbours and filtered, so a very narrow scope
over a huge index can see fewer than `k` hits). Superseded notes still sort last. Output caps are unchanged (k ≤ 100).

The v2 ranking (`BRAIN_SEARCH=hybrid`, `brain/search.py`) leaves common English words (PostgreSQL's stop word list) and the owner's name out
of its text half, unless the other words find nothing. The exact-name lookup and the embedding get the whole question.

## Open, for a decision: the prefixes of nomic-embed-text
The model is made for texts that begin with what they are for: `search_query: ` before a question, `search_document: ` before a note
([model card](https://huggingface.co/nomic-ai/nomic-embed-text-v1.5)). We send neither, and Ollama's `/api/embed` gets our text as it is. Adding
them means:
- the query side (brain-mcp) and the note side (indexer) change together: one with and one without compare badly;
- every note is embedded again, with the rebuild of "Turning embeddings on in production"; until it is done the vector half is a mix;
- the prefix belongs to this model only: another `BRAIN_EMBED_MODEL` has its own or none;
- `SUGGESTED_LINK`'s threshold (0.85) was set on vectors without it and has to be looked at again.
Measure first: `python -m brain.eval` with and without, on the same questions. Nothing of it is built.

## SUGGESTED_LINK (for your review)
`scripts/brain-dev.sh suggest-links [--threshold 0.85] [--top-k 3]` recomputes `SUGGESTED_LINK {score, created_at}` edges for
similar note pairs that are not already linked, then lists them; `--list` only prints. They are never real relations:
no MCP tool traverses them, nothing is written to Drive, and accepting one means adding a `[[link]]` or `relations:` entry
in the note yourself. `brain rebuild` recreates them at the end when embeddings are on.

## Verify
`uv run pytest tests/brain/test_embed.py` (fake embedder: what is embedded, hash-based re-embedding, Ollama-down, RRF, no body
text ever sent) and, against a DISPOSABLE Neo4j, `NEO4J_TEST_URI=bolt://… uv run pytest tests/brain/test_embed_live.py` (real
vector index, scope filters before ranking, suggestions not traversable). Live: `ollama list`, set the flag, restart the
indexer, then `search_notes` with a query whose words are not in any title.
