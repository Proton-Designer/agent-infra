"""W2-5: the reader runs only what brain/mcp/scope.py built, a note read without SEE() is refused, nothing else in brain-mcp talks
to Neo4j, and (on a real Neo4j) an agent without the Deen grant gets no Deen note, title or count from any tool."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from brain.mcp import scope
from brain.mcp.access import Access
from brain.mcp.reader import Neo4jReader

PUB = Access("pub", "public", False, ("personal",), False, False, deny=("personal/deen",))
MCP = Path(scope.__file__).parent


def test_a_read_that_forgets_a_note_is_refused_before_it_runs():
    for bad in (
        "MATCH (n:Note) RETURN n.title",
        "MATCH (n:Note) WHERE SEE(n) MATCH (n)-[:LINKS_TO]->(m:Note) RETURN m.title",
        "MATCH (n:Note) WHERE SEE(n) MATCH (n)--(b) RETURN b.title",
        "MATCH (a:Note)-[r]->(s:Stub) WHERE SEE(a) RETURN s.name",  # a stub needs its edge's domain
        "MATCH (:Note) RETURN count(*)",
        "MATCH ({drive_id: $id}) RETURN 1",
        "CALL db.index.fulltext.queryNodes('note_text', $q) YIELD node AS n RETURN n.title",
        "CALL db.index.fulltext.queryNodes('note_text', $q) YIELD node, score RETURN node.title",
        "MATCH p = shortestPath((a:Note)-[*..3]-(b:Note)) WHERE SEE(a) AND SEE(b) RETURN [x IN nodes(p) | x.title]",
        # a node reached through its relationship or a path, never bound where SEE() could be asked of it
        "MATCH (n:Note) WHERE SEE(n) MATCH (n)-[r]->() RETURN endNode(r).title",
        "MATCH ()-[r]->() RETURN startNode(r).title",
        "MATCH (n:Note) WHERE SEE(n) MATCH (n)-[r]->() RETURN ENDNODE( r ) AS other",
        "MATCH (n:Note) WHERE SEE(n) MATCH (n)-[r]->() WITH endNode(r) AS m RETURN m.title",
        "MATCH (n:Note) WHERE SEE(n) MATCH (n)-[r]->() RETURN properties(endNode(r))",
        "MATCH (n:Note) WHERE SEE(n) MATCH (n)-[r]->() RETURN endNode(r) = n.title",
        "MATCH (n:Note) WHERE SEE(n) MATCH p = (n)-[:LINKS_TO]->() RETURN p",
        "MATCH (n:Note) WHERE SEE(n) MATCH (n)-[r]->() RETURN [x IN nodes(p) | x.title]",
    ):
        with pytest.raises(scope.UnscopedRead):
            scope.scoped(PUB, bad)
    # comparing which end a node is stays allowed
    scope.scoped(
        PUB, "MATCH (n:Note) WHERE SEE(n) MATCH (n)-[r]->() RETURN startNode(r) = n AS outgoing"
    )
    q = scope.scoped(
        PUB, "MATCH (n:Note {drive_id: $id}) WHERE SEE(n) RETURN count(n)", {"id": "x"}
    )
    assert "SEE(" not in q.text and "$domains" in q.text and "$deny" in q.text
    assert q.params == {"id": "x", "domains": ["personal"], "deny": ["personal/deen"]}


@pytest.mark.guard
def test_only_the_scope_module_makes_a_query():
    with pytest.raises(scope.UnscopedRead):
        scope.Query("MATCH (n) RETURN n")
    with pytest.raises(scope.UnscopedRead):
        scope.Query("MATCH (n) RETURN n", {}, object())


async def test_the_reader_refuses_a_plain_string():
    with pytest.raises(scope.UnscopedRead):
        await Neo4jReader(None)._run("MATCH (n:Note) RETURN n")  # type: ignore[arg-type]  # noqa: SLF001


@pytest.mark.guard
def test_nothing_else_in_brain_mcp_reaches_neo4j():
    """Static: one function runs Cypher; the indexer's graph module is not imported; each escape hatch has one user."""
    runs, admins, metas, imports, match_text = [], [], [], [], []
    for path in sorted(MCP.glob("*.py")):
        tree = ast.parse(path.read_text())
        for fn in [
            n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
        ]:
            for node in ast.walk(fn):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                name, owner = node.func.attr, ast.unparse(node.func.value)
                if name in (
                    "session",
                    "execute_read",
                    "execute_write",
                    "execute_query",
                    "begin_transaction",
                ) or (name == "run" and owner == "tx"):
                    runs.append((path.name, fn.name))
                if owner == "scope" and name == "admin":
                    admins.append((path.name, fn.name))
                if owner == "scope" and name == "meta":
                    metas.append((path.name, fn.name))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "brain.graph":
                imports.append(path.name)
            if isinstance(node, ast.Import) and any(a.name == "brain.graph" for a in node.names):
                imports.append(path.name)
        if path.name not in ("scope.py", "reader.py") and re.search(
            r"\bMATCH \(", path.read_text()
        ):
            match_text.append(path.name)
    assert {r for r in runs} == {("reader.py", "_run"), ("reader.py", "work")}
    assert admins == [("reader.py", "cypher")]
    assert {f for _, f in metas} == {"_check_model", "stats", "index_age_s", "ping"}
    assert imports == [] and match_text == []
    for name, text in scope.META.items():  # none of the unscoped queries reads a note
        assert ":Note)" not in text and ":Note " not in text and ":Note{" not in text, name
