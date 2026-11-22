"""Cypher text for the graph layer, with the safety rules in one place.

Rules (docs/10 §4, CLAUDE.md): every user-derived value (titles, names, tags, paths, relation
kinds) reaches Neo4j as a PARAMETER, never in query text. Relationship types cannot be
parameters, so the only way one enters query text is `rel()`, which accepts nothing outside the
fixed vocabulary below: the whitelist plus the structural types this module owns.
"""

from __future__ import annotations

from typing import LiteralString

from brain.model import RELATION_WHITELIST

STRUCTURAL = ("LINKS_TO", "RELATES", "HAS_TAG", "IN_FOLDER", "IN_DOMAIN", "HAS_KEY")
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

VECTOR_INDEX: LiteralString = (
    "CREATE VECTOR INDEX note_vec IF NOT EXISTS FOR (n:Note) ON (n.embedding) "
    "OPTIONS { indexConfig: { `vector.dimensions`: 768, "
    "`vector.similarity_function`: 'cosine' } }"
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
        "ON CREATE SET s.first_seen = $now, s.display = n.title "
        + _merge_onto(rel_type, "s", ", r2.domain = src.domain")
        + (" DELETE r" if stale_only else "")
    )


DELETE_NOTE = "MATCH (n:Note {drive_id: $id}) DETACH DELETE n"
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
CLEAR_ALL: LiteralString = (
    "MATCH (n) WHERE n:Note OR n:Folder OR n:Tag OR n:Stub OR n:Domain OR n:NoteKey "
    "OR n:IndexerRun CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 1000 ROWS"
)
