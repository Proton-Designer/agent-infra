"""Cypher text for the graph layer, with the safety rules in one place.

Rules (docs/10 §4, CLAUDE.md): every user-derived value (titles, names, tags, paths, relation
kinds) reaches Neo4j as a PARAMETER, never in query text. Relationship types cannot be
parameters, so the only way one enters query text is `rel()`, which accepts nothing outside the
fixed vocabulary below: the whitelist plus the structural types this module owns.
"""

from __future__ import annotations

from typing import LiteralString, cast

from brain.model import RELATION_WHITELIST

STRUCTURAL = (
    "LINKS_TO", "RELATES", "HAS_TAG", "IN_FOLDER", "IN_DOMAIN", "HAS_KEY",
    "SUGGESTED_LINK",  # similarity suggestion for the owner's review: never a note edge (not in NOTE_EDGE_TYPES)
)  # fmt: skip
ALLOWED_REL_TYPES: frozenset[str] = frozenset(RELATION_WHITELIST) | frozenset(STRUCTURAL)

# Edge types that point from a note to another note/stub (what a stub can receive).
NOTE_EDGE_TYPES: tuple[str, ...] = ("LINKS_TO", *RELATION_WHITELIST, "RELATES")
# Everything a note owns on its outgoing side (deleted and recreated on each upsert).
OUTGOING_TYPES: tuple[str, ...] = (*NOTE_EDGE_TYPES, "HAS_TAG", "IN_FOLDER", "IN_DOMAIN", "HAS_KEY")


def rel(rel_type: str) -> str:
    """The backticked relationship type for query text; ValueError unless it is allowed."""
    if rel_type not in ALLOWED_REL_TYPES:
        raise ValueError(f"relationship type not allowed: {rel_type!r}")
    return f"`{rel_type}`"


def rel_union(types: tuple[str, ...]) -> str:
    """`A|B|C` for a pattern like `-[r:A|B|C]->`."""
    return "|".join(t for t in (rel(x)[1:-1] for x in types))


SCHEMA: tuple[LiteralString, ...] = (
    "CREATE CONSTRAINT note_id IF NOT EXISTS FOR (n:Note) REQUIRE n.drive_id IS UNIQUE",
    "CREATE CONSTRAINT folder_id IF NOT EXISTS FOR (f:Folder) REQUIRE f.drive_id IS UNIQUE",
    "CREATE CONSTRAINT tag_name IF NOT EXISTS FOR (t:Tag) REQUIRE t.name IS UNIQUE",
    "CREATE CONSTRAINT stub_name IF NOT EXISTS FOR (s:Stub) REQUIRE s.name IS UNIQUE",
    "CREATE CONSTRAINT domain_name IF NOT EXISTS FOR (d:Domain) REQUIRE d.name IS UNIQUE",
    "CREATE CONSTRAINT note_key IF NOT EXISTS FOR (k:NoteKey) REQUIRE k.key IS UNIQUE",
    "CREATE CONSTRAINT run_id IF NOT EXISTS FOR (r:IndexerRun) REQUIRE r.id IS UNIQUE",
    "CREATE INDEX note_title IF NOT EXISTS FOR (n:Note) ON (n.title)",
    "CREATE INDEX note_domain IF NOT EXISTS FOR (n:Note) ON (n.domain)",
    "CREATE INDEX note_modified IF NOT EXISTS FOR (n:Note) ON (n.modified_time)",
    "CREATE FULLTEXT INDEX note_text IF NOT EXISTS FOR (n:Note) "
    "ON EACH [n.title, n.summary, n.aliases_text, n.tags_text]",
)

VECTOR_INDEX_NAME = "note_vec"


def vector_index(dims: int) -> LiteralString:
    """CREATE VECTOR INDEX for `dims` (an int clamped here: index options cannot be parameters)."""
    d = int(dims)
    if not 1 <= d <= 4096:
        raise ValueError("embedding dimensions out of range")
    text = (
        f"CREATE VECTOR INDEX {VECTOR_INDEX_NAME} IF NOT EXISTS FOR (n:Note) ON (n.embedding) "
        f"OPTIONS {{ indexConfig: {{ `vector.dimensions`: {d}, "
        "`vector.similarity_function`: 'cosine' } }"
    )
    return cast(LiteralString, text)  # d is an int in 1..4096: nothing user-supplied is in the text


DROP_VECTOR_INDEX: LiteralString = f"DROP INDEX {VECTOR_INDEX_NAME} IF EXISTS"
EMBED_META_GET: LiteralString = (
    "MATCH (m:BrainMeta {key: 'embedding'}) RETURN m.model AS model, m.dims AS dims"
)
EMBED_META_SET: LiteralString = (
    "MERGE (m:BrainMeta {key: 'embedding'}) SET m.model = $model, m.dims = $dims"
)
CLEAR_EMBEDDINGS: LiteralString = (
    "MATCH (n:Note) WHERE n.embedding IS NOT NULL REMOVE n.embedding, n.embed_done"
)
PENDING_EMBEDDINGS: LiteralString = (
    "MATCH (n:Note) WHERE n.embed_src IS NOT NULL AND (n.embed_done IS NULL OR n.embed_done <> n.embed_src) "
    "RETURN n.drive_id AS drive_id, n.title AS title, n.aliases AS aliases, n.tags AS tags, "
    "n.summary AS summary, n.summary_source AS summary_source, n.abstract AS abstract, n.topics AS topics, "
    "n.embed_src AS embed_src LIMIT $limit"
)
SET_EMBEDDING: LiteralString = (
    "MATCH (n:Note {drive_id: $id}) WHERE n.embed_src = $src "
    "SET n.embedding = $vec, n.embed_done = $src RETURN count(n) AS c"
)
# Similar pairs for the owner's review. Both ends must be fully embedded; pairs are stored once,
# low drive_id -> high; existing real edges (any note relation) in either direction exclude a pair.
SUGGEST_CLEAR: LiteralString = "MATCH ()-[s:SUGGESTED_LINK]->() DELETE s"
SUGGEST_PAIRS = (
    "MATCH (a:Note) WHERE a.embedding IS NOT NULL AND a.embed_done = a.embed_src "
    "CALL db.index.vector.queryNodes('note_vec', $kk, a.embedding) YIELD node AS b, score "
    "WHERE b <> a AND score >= $threshold AND b.embed_done = b.embed_src "
    "WITH a, b, score ORDER BY score DESC "
    "WITH a, collect({b: b, score: score})[..$top_k] AS best UNWIND best AS hit "
    "WITH CASE WHEN a.drive_id < hit.b.drive_id THEN a ELSE hit.b END AS lo, "
    "CASE WHEN a.drive_id < hit.b.drive_id THEN hit.b ELSE a END AS hi, hit.score AS score "
    "WHERE NOT EXISTS { MATCH (lo)-[r:" + rel_union(NOTE_EDGE_TYPES) + "]-(hi) } "
    "WITH lo, hi, max(score) AS score ORDER BY score DESC LIMIT $max_pairs "
    "MERGE (lo)-[s:SUGGESTED_LINK]->(hi) SET s.score = score, s.created_at = $now RETURN count(s) AS c"
)
SUGGEST_LIST: LiteralString = (
    "MATCH (a:Note)-[s:SUGGESTED_LINK]->(b:Note) RETURN a.title AS a_title, a.path AS a_path, "
    "a.domain AS a_domain, b.title AS b_title, b.path AS b_path, b.domain AS b_domain, "
    "s.score AS score, s.created_at AS created_at ORDER BY s.score DESC LIMIT $limit"
)
VECTOR_SEARCH: LiteralString = (
    "CALL db.index.vector.queryNodes('note_vec', $kk, $vec) YIELD node AS n, score "
)

# --- notes -------------------------------------------------------------------------------------
MERGE_NOTE = "MERGE (n:Note {drive_id: $id}) SET n += $props"

DELETE_OUTGOING = (
    "MATCH (n:Note {drive_id: $id})-[r:" + rel_union(OUTGOING_TYPES) + "]->() DELETE r"
)

LINK_FOLDER = (
    "MATCH (n:Note {drive_id: $id}) MERGE (f:Folder {drive_id: $folder_id}) "
    "MERGE (n)-[:IN_FOLDER]->(f)"
)
LINK_DOMAIN = (
    "MATCH (n:Note {drive_id: $id}) MERGE (d:Domain {name: $domain}) MERGE (n)-[:IN_DOMAIN]->(d)"
)
LINK_TAGS = (
    "MATCH (n:Note {drive_id: $id}) UNWIND $tags AS tag "
    "MERGE (t:Tag {name: tag}) MERGE (n)-[:HAS_TAG]->(t)"
)
LINK_KEYS = (
    "MATCH (n:Note {drive_id: $id}) UNWIND $keys AS key "
    "MERGE (k:NoteKey {key: key}) MERGE (n)-[:HAS_KEY]->(k)"
)

# --- resolution --------------------------------------------------------------------------------
# docs/10 §3/§9: a title match beats an alias match; among several notes the most recently
# modified wins (then the lowest id, for determinism); more than one candidate = ambiguous.
_BEST = (
    "WITH k.key AS key, c ORDER BY (c.title_key = key) DESC, "
    "coalesce(c.modified_time, '') DESC, c.drive_id "
    "WITH key, collect(c) AS cs WITH key, cs[0] AS best, size(cs) > 1 AS amb "
)
_AMBIGUOUS = "CASE WHEN amb THEN true ELSE null END"

OLD_STATE = (
    "OPTIONAL MATCH (n:Note {drive_id: $id}) OPTIONAL MATCH (n)-[:HAS_KEY]->(k) "
    "WITH n, collect(DISTINCT k.key) AS keys OPTIONAL MATCH (n)-[:HAS_TAG]->(t) "
    "RETURN keys, collect(DISTINCT t.name) AS tags"
)
# Which of the note's names are also held by OTHER notes? (decides whether re-resolution is needed)
SHARED_KEYS = (
    "MATCH (k:NoteKey) WHERE k.key IN $keys MATCH (k)<-[:HAS_KEY]-(c:Note) "
    "WHERE c.drive_id <> $id RETURN count(c) AS c"
)
WAITING_STUBS = "MATCH (s:Stub) WHERE s.name IN $keys RETURN count(s) AS c"

RESOLVE_KEYS = (
    "MATCH (k:NoteKey) WHERE k.key IN $keys "
    "MATCH (k)<-[:HAS_KEY]-(c:Note) WHERE c.drive_id <> $id "
    + _BEST
    + "RETURN key, best.drive_id AS drive_id, amb AS ambiguous"
)
SET_WARNINGS = "MATCH (n:Note {drive_id: $id}) SET n.link_warnings = $warnings"

LINK_TO_NOTES = (
    "MATCH (n:Note {drive_id: $id}) UNWIND $items AS i "
    "MATCH (t:Note {drive_id: i.target}) "
    "MERGE (n)-[r:LINKS_TO {key: i.key}]->(t) SET r.count = coalesce(r.count, 0) + i.count, r.key = i.key, "
    "r.ambiguous = CASE WHEN i.ambiguous THEN true ELSE null END, r.domain = null"
)
# Edges to a stub carry the LINKING note's domain (r.domain): readers filter by it, so a stub
# never reveals a name that is linked only from a domain the caller cannot read.
LINK_TO_STUBS = (
    "MATCH (n:Note {drive_id: $id}) UNWIND $items AS i "
    "MERGE (s:Stub {name: i.key}) ON CREATE SET s.first_seen = $now, s.display = i.name "
    "MERGE (n)-[r:LINKS_TO {key: i.key}]->(s) SET r.count = coalesce(r.count, 0) + i.count, r.key = i.key, "
    "r.domain = $domain"
)


def relation_to_notes(rel_type: str) -> str:
    return (
        "MATCH (n:Note {drive_id: $id}) UNWIND $items AS i "
        "MATCH (t:Note {drive_id: i.target}) "
        f"MERGE (n)-[r:{rel(rel_type)} {{key: i.key}}]->(t) SET r.key = i.key, "
        "r.ambiguous = CASE WHEN i.ambiguous THEN true ELSE null END, r.domain = null"
    )


def relation_to_stubs(rel_type: str) -> str:
    return (
        "MATCH (n:Note {drive_id: $id}) UNWIND $items AS i "
        "MERGE (s:Stub {name: i.key}) ON CREATE SET s.first_seen = $now, s.display = i.name "
        f"MERGE (n)-[r:{rel(rel_type)} {{key: i.key}}]->(s) SET r.key = i.key, r.domain = $domain"
    )


GENERIC_TO_NOTES = (
    "MATCH (n:Note {drive_id: $id}) UNWIND $items AS i "
    "MATCH (t:Note {drive_id: i.target}) "
    "MERGE (n)-[r:RELATES {kind: i.kind, key: i.key}]->(t) SET r.key = i.key, "
    "r.ambiguous = CASE WHEN i.ambiguous THEN true ELSE null END, r.domain = null"
)
GENERIC_TO_STUBS = (
    "MATCH (n:Note {drive_id: $id}) UNWIND $items AS i "
    "MERGE (s:Stub {name: i.key}) ON CREATE SET s.first_seen = $now, s.display = i.name "
    "MERGE (n)-[r:RELATES {kind: i.kind, key: i.key}]->(s) SET r.key = i.key, r.domain = $domain"
)


def _merge_onto(rel_type: str, target: str, extra: str = "") -> str:
    """MERGE a copy of edge `r` from `src` onto `target`; LINKS_TO counts are SUMMED (a source
    that linked both the old stub name and an alias must not lose a count)."""
    if rel_type == "LINKS_TO":
        return (
            f"MERGE (src)-[r2:LINKS_TO {{key: r.key}}]->({target}) "
            f"SET r2.count = coalesce(r2.count, 0) + coalesce(r.count, 0), r2.key = r.key{extra}"
        )
    if rel_type == "RELATES":
        return f"MERGE (src)-[r2:RELATES {{kind: r.kind, key: r.key}}]->({target}) SET r2.key = r.key{extra}"
    return f"MERGE (src)-[r2:{rel(rel_type)} {{key: r.key}}]->({target}) SET r2.key = r.key{extra}"


def move_stub_edges(rel_type: str, *, only_keys: bool) -> str:
    """Re-point edges that target a stub onto the best note owning the stub's name, then the
    caller deletes the stub. `only_keys`: stubs named in $keys (one note's upsert); otherwise
    every resolvable stub (resolve_stubs)."""
    flt = "k.key IN $keys" if only_keys else "EXISTS { MATCH (:Stub {name: k.key}) }"
    return (
        f"MATCH (k:NoteKey) WHERE {flt} MATCH (k)<-[:HAS_KEY]-(c:Note) "
        + _BEST
        + "MATCH (s:Stub {name: key}) "
        + f"MATCH (src)-[r:{rel(rel_type)}]->(s) WHERE src <> best "
        + _merge_onto(rel_type, "best", f", r2.ambiguous = {_AMBIGUOUS}, r2.domain = null")
        + " DELETE r"
    )


def reresolve_incoming(rel_type: str) -> str:
    """After a note takes names that other notes also hold: edges keyed by those names that point
    at a less-preferred note move to the best one."""
    return (
        "MATCH (k:NoteKey) WHERE k.key IN $keys MATCH (k)<-[:HAS_KEY]-(c:Note) "
        + _BEST
        + f"MATCH (src:Note)-[r:{rel(rel_type)}]->(old:Note) "
        "WHERE r.key = key AND old <> best AND src <> best "
        + _merge_onto(rel_type, "best", f", r2.ambiguous = {_AMBIGUOUS}, r2.domain = null")
        + " DELETE r"
    )


def flag_ambiguity(rel_type: str) -> str:
    return (
        "MATCH (k:NoteKey) WHERE k.key IN $keys MATCH (k)<-[:HAS_KEY]-(c:Note) "
        + _BEST
        + f"MATCH (src:Note)-[r:{rel(rel_type)}]->(best) WHERE r.key = key "
        f"SET r.ambiguous = {_AMBIGUOUS}"
    )


DELETE_STUBS_BY_KEYS = "MATCH (s:Stub) WHERE s.name IN $keys DETACH DELETE s"
DELETE_RESOLVED_STUBS = (
    "MATCH (s:Stub) WHERE EXISTS { MATCH (:NoteKey {key: s.name})<-[:HAS_KEY]-(:Note) } "
    "WITH collect(s) AS dead WITH dead, size(dead) AS c "
    "FOREACH (x IN dead | DETACH DELETE x) RETURN c"
)

# --- incoming edges that must become stubs ---------------------------------------------------------


def edges_to_stub(rel_type: str, *, stale_only: bool = False) -> str:
    """Incoming edges of note $id become edges to a stub named by the edge's own key (so alias
    links survive), carrying the linking note's domain. `stale_only`: only edges whose key is no
    longer one of the note's names ($keys): after a rename or a dropped alias."""
    cond = " AND r.key IS NOT NULL AND NOT r.key IN $keys" if stale_only else ""
    return (
        f"MATCH (n:Note {{drive_id: $id}})<-[r:{rel(rel_type)}]-(src) WHERE src <> n{cond} "
        "MERGE (s:Stub {name: coalesce(r.key, n.title_key)}) "
        "ON CREATE SET s.first_seen = $now, s.display = coalesce(r.key, n.title_key) "  # never the removed note's title
        + _merge_onto(rel_type, "s", ", r2.domain = src.domain")
        + (" DELETE r" if stale_only else "")
    )


DELETE_NOTE = "MATCH (n:Note {drive_id: $id}) DETACH DELETE n"

# --- indexer v2 (TASK-218) -----------------------------------------------------------------------
# A removed note leaves a marker with NO :Note label and nothing but id and time, so no tool query can see it.
MERGE_TOMBSTONE = "MERGE (t:Tombstone {drive_id: $id}) SET t.deleted_at = $now"
DELETE_TOMBSTONE = "MATCH (t:Tombstone {drive_id: $id}) DELETE t"
PURGE_TOMBSTONES = "MATCH (t:Tombstone) WHERE t.deleted_at < $before DELETE t"
TOUCH_NOTE = (
    "MATCH (n:Note {drive_id: $id}) SET n.md5 = $md5, n.modified_time = $modified_time, "
    "n.size = $size, n.indexed_at = $now"
)
# names held by more than one note: never auto-linked
COLLIDING_KEYS = (
    "MATCH (k:NoteKey)<-[:HAS_KEY]-(n:Note) WITH k.key AS key, n.drive_id AS id ORDER BY key, id "
    "WITH key, collect(id) AS ids WHERE size(ids) > 1 RETURN key, ids"
)


def unlink_ambiguous(rel_type: str) -> str:
    """Edges keyed by a colliding name go back to a stub of that name."""
    return (
        f"MATCH (src:Note)-[r:{rel(rel_type)}]->(n:Note) WHERE r.key IN $keys "
        "MERGE (s:Stub {name: r.key}) ON CREATE SET s.first_seen = $now, s.display = r.key "
        + _merge_onto(rel_type, "s", ", r2.domain = src.domain")
        + " DELETE r"
    )


DETECTOR_EDGES: LiteralString = (
    "MATCH (n:Note)-[r]->(m) WHERE type(r) IN $types AND (m:Note OR m:Stub) "
    "RETURN n.drive_id AS src, type(r) AS type, m.drive_id AS dst, m.name AS stub"
)
SNAPSHOT_NOTES: LiteralString = "MATCH (n:Note) RETURN n.drive_id AS id, properties(n) AS props"
SNAPSHOT_EDGES: LiteralString = "MATCH (n:Note)-[r]->() WHERE r.key IS NOT NULL RETURN n.drive_id AS src, type(r) AS type, r.key AS key"
DELETE_ORPHAN_KEYS = "MATCH (k:NoteKey) WHERE k.key IN $keys AND NOT (k)<-[:HAS_KEY]-() DELETE k"
DELETE_ORPHAN_TAGS = "MATCH (t:Tag) WHERE t.name IN $tags AND NOT (t)<-[:HAS_TAG]-() DELETE t"

# --- folders, runs, reset ------------------------------------------------------------------------
MERGE_FOLDER = "MERGE (f:Folder {drive_id: $id}) SET f.name = $name, f.path = $path"
DELETE_FOLDER_PARENT = "MATCH (f:Folder {drive_id: $id})-[r:`IN_FOLDER`]->() DELETE r"
LINK_FOLDER_PARENT = (
    "MATCH (f:Folder {drive_id: $id}) MERGE (p:Folder {drive_id: $parent}) "
    "MERGE (f)-[:IN_FOLDER]->(p)"
)
DELETE_FOLDER = "MATCH (f:Folder {drive_id: $id}) DETACH DELETE f"
MERGE_RUN = "MERGE (r:IndexerRun {id: $id}) SET r += $props"
NOTE_COUNT: LiteralString = (
    "MATCH (n:Note) RETURN count(n) AS notes"  # from the store's own counter, no scan
)
COUNTS: LiteralString = (
    "CALL () { MATCH (n:Note) RETURN count(n) AS notes } "
    "CALL () { MATCH (:Note)-[r]->() WHERE type(r) <> 'SUGGESTED_LINK' RETURN count(r) AS links } "
    "CALL () { MATCH (n:Note) WHERE n.embedding IS NOT NULL RETURN count(n) AS embedded } "
    "CALL () { MATCH ()-[r:SUGGESTED_LINK]->() RETURN count(r) AS suggested } "
    "RETURN notes, links, embedded, suggested"
)
# item 30: notes under Business, for brain/company.py to decide which may be offered (pointers only)
BUSINESS_NOTES: LiteralString = (
    "MATCH (n:Note) WHERE n.domain = 'business' OR n.domain STARTS WITH 'business/' "
    "RETURN n.drive_id AS drive_id, n.title AS title, n.type AS type, n.domain AS domain, n.tags AS tags, "
    "n.summary AS summary, toString(n.modified_time) AS modified_time, n.status AS status, n.path AS path"
)
CLEAR_ALL: LiteralString = (
    "MATCH (n) WHERE n:Note OR n:Folder OR n:Tag OR n:Stub OR n:Domain OR n:NoteKey "
    "OR n:IndexerRun OR n:BrainMeta OR n:Tombstone CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 1000 ROWS"
)
