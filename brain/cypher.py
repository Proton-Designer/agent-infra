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

# Which of these name keys already belong to OTHER notes? One note per key wins (lowest id).
RESOLVE_KEYS = (
    "MATCH (k:NoteKey) WHERE k.key IN $keys "
    "MATCH (k)<-[:HAS_KEY]-(t:Note) WHERE t.drive_id <> $id "
    "RETURN k.key AS key, min(t.drive_id) AS drive_id"
)

LINK_TO_NOTES = (
    "MATCH (n:Note {drive_id: $id}) UNWIND $items AS i "
    "MATCH (t:Note {drive_id: i.target}) "
    "MERGE (n)-[r:LINKS_TO]->(t) SET r.count = coalesce(r.count, 0) + i.count, r.key = i.key"
)
LINK_TO_STUBS = (
    "MATCH (n:Note {drive_id: $id}) UNWIND $items AS i "
    "MERGE (s:Stub {name: i.key}) ON CREATE SET s.first_seen = $now, s.display = i.name "
    "MERGE (n)-[r:LINKS_TO]->(s) SET r.count = coalesce(r.count, 0) + i.count, r.key = i.key"
)


def relation_to_notes(rel_type: str) -> str:
    return (
        "MATCH (n:Note {drive_id: $id}) UNWIND $items AS i "
        "MATCH (t:Note {drive_id: i.target}) "
        f"MERGE (n)-[r:{rel(rel_type)}]->(t) SET r.key = i.key"
    )


def relation_to_stubs(rel_type: str) -> str:
    return (
        "MATCH (n:Note {drive_id: $id}) UNWIND $items AS i "
        "MERGE (s:Stub {name: i.key}) ON CREATE SET s.first_seen = $now, s.display = i.name "
        f"MERGE (n)-[r:{rel(rel_type)}]->(s) SET r.key = i.key"
    )


GENERIC_TO_NOTES = (
    "MATCH (n:Note {drive_id: $id}) UNWIND $items AS i "
    "MATCH (t:Note {drive_id: i.target}) "
    "MERGE (n)-[r:RELATES {kind: i.kind}]->(t) SET r.key = i.key"
)
GENERIC_TO_STUBS = (
    "MATCH (n:Note {drive_id: $id}) UNWIND $items AS i "
    "MERGE (s:Stub {name: i.key}) ON CREATE SET s.first_seen = $now, s.display = i.name "
    "MERGE (n)-[r:RELATES {kind: i.kind}]->(s) SET r.key = i.key"
)


def move_stub_edges(rel_type: str, *, only_keys: bool) -> str:
    """Re-point edges that target a stub onto the note that now owns the stub's name, then the
    caller deletes the stub. `only_keys` limits it to stubs named in $keys (one note's upsert);
    otherwise every resolvable stub is merged (resolve_stubs)."""
    pick = (
        "MATCH (s:Stub) WHERE s.name IN $keys MATCH (n:Note {drive_id: $id}) "
        if only_keys
        else "MATCH (s:Stub) MATCH (:NoteKey {key: s.name})<-[:HAS_KEY]-(c:Note) "
        "WITH s, min(c.drive_id) AS nid MATCH (n:Note {drive_id: nid}) "
    )
    merge = (
        "MERGE (src)-[r2:RELATES {kind: r.kind}]->(n) SET r2.key = r.key"
        if rel_type == "RELATES"
        else f"MERGE (src)-[r2:{rel(rel_type)}]->(n) SET r2 += properties(r)"
    )
    return pick + f"MATCH (src)-[r:{rel(rel_type)}]->(s) WHERE src <> n " + merge + " DELETE r"


DELETE_STUBS_BY_KEYS = "MATCH (s:Stub) WHERE s.name IN $keys DETACH DELETE s"
DELETE_RESOLVED_STUBS = (
    "MATCH (s:Stub) WHERE EXISTS { MATCH (:NoteKey {key: s.name})<-[:HAS_KEY]-(:Note) } "
    "WITH collect(s) AS dead WITH dead, size(dead) AS c "
    "FOREACH (x IN dead | DETACH DELETE x) RETURN c"
)

# --- delete a note: incoming edges survive as stubs ---------------------------------------------


def edges_to_stub(rel_type: str) -> str:
    merge = (
        "MERGE (src)-[r2:RELATES {kind: r.kind}]->(s) SET r2.key = r.key"
        if rel_type == "RELATES"
        else f"MERGE (src)-[r2:{rel(rel_type)}]->(s) SET r2 += properties(r)"
    )
    return (
        "MATCH (n:Note {drive_id: $id})<-[r:" + rel(rel_type) + "]-(src) WHERE src <> n "
        "MERGE (s:Stub {name: coalesce(r.key, n.title_key)}) "
        "ON CREATE SET s.first_seen = $now, s.display = n.title " + merge
    )


DELETE_NOTE = "MATCH (n:Note {drive_id: $id}) DETACH DELETE n"
DELETE_ORPHAN_KEYS = "MATCH (k:NoteKey) WHERE NOT (k)<-[:HAS_KEY]-() DELETE k"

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
    "OR n:IndexerRun CALL { WITH n DETACH DELETE n } IN TRANSACTIONS OF 1000 ROWS"
)
