# Runbook: Google Docs as brain notes (Phase 5, TASK-028)

Google Docs under the Atlas root are indexed like `.md` notes. Pointers only (ADR 0001): Drive exports the Doc (`files.export`, `text/markdown`, falling back to `text/plain` when markdown is not offered), the bytes are parsed in memory and dropped, nothing is stored or cached.

## What the indexer does with a Doc
- **Title** = the Doc's name. **Domain** from the folder chain (e.g. `Personal/Deen/Quran` → `personal/deen/quran`). `_Private` (top-level) is never indexed or exported.
- **Header:** the Docs exporter flattens frontmatter into paragraphs and escapes markdown, so the export is normalised first: `\[\[Link\]\]` → `[[Link]]`, and a leading run of `key: value` paragraphs for the known keys (type, tags, aliases, summary, status, owner, created, domain, visibility, relations, title, superseded_by) becomes a frontmatter block (a closing `---` line is consumed). A real `---` block is kept. Put the header at the very top of the Doc, one `key: value` per line.
- **Links:** `[[wikilinks]]` and the header relations become graph edges exactly as for `.md`. `visibility: private` in the header means the Doc is not indexed (removed if it was).
- **Change detection:** Docs have no md5, so `modifiedTime` is the version; an unchanged Doc is not exported again.
- **Size:** an export over 1 MB is not parsed (metadata only), same as `.md`.
- Sheets/Slides/other Google-native files stay metadata-only (not exported).

## read_note on a Doc
Same tool, scopes (`brain:read_content:<domain>`), envelope and caps (60,000 chars, 1 MB); it exports live, normalises, re-checks `visibility: private`, the folder (a Doc moved since the last index fails closed) and the domain. `index_stale` compares modifiedTime for Docs.

## Notes
- The Drive credential (service account or OAuth) needs read access only (`drive.readonly`); `files.export` works with it.
- UNVERIFIED against live Drive: the real `GoogleDrive.export` (chunked `export_media`, aborts past the cap) and the exact shape Google's markdown exporter produces for a header; tests use the in-memory fake. First live check: put a Doc with a header and a `[[link]]` in a test folder, run `scripts/brain-dev.sh run`, then `search_notes`.

## Private flag and limits (review fixes)
- A Doc is treated as private if `visibility: private` appears within its first 40 non-empty lines in any shape (frontmatter, a `key: value` paragraph after an unknown key or a `# Title`, **bold**, a table cell; case-insensitive). The scan fails closed: a false positive only hides a note. The same check runs in the indexer and in `read_note`.
- Google's own export limit (403 `exportSizeLimitExceeded`, ~10 MB) is treated like our 1 MB cap: the Doc is metadata-only, not an error.
- `files.export` may ignore Range and return the whole body (bounded by Google's limit) before our cap is checked; memory is at most the cap plus one 256 KB chunk on the chunked path.
