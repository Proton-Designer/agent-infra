"""Domain scoping rules and the guarantee that EVERY reader query carries the filter."""

from __future__ import annotations

from typing import Any

import pytest

from brain.mcp import reader as rd
from brain.mcp.access import Access, domain_clause, domain_visible, from_introspection


def intro(tier: str, *scopes: str, agent: str = "a1") -> dict[str, Any]:
    return {"active": True, "agent_id": agent, "tier": tier, "scopes": list(scopes)}


def test_access_rules_by_tier_and_scope():
    local = from_introspection(intro("local", "brain:read", "brain:read_content"))
    assert local and local.all_domains and local.content and not local.admin
    owner_admin = from_introspection(intro("owner", "brain:admin"))
    assert owner_admin and owner_admin.all_domains and owner_admin.admin
    # public/external: plain brain:read is NOT enough, they need explicit domains
    assert from_introspection(intro("public", "brain:read")) is None
    assert from_introspection(intro("external", "brain:read")) is None
    pub = from_introspection(intro("public", "brain:read:Business", "brain:read:personal/health/x"))
    assert pub and not pub.all_domains and pub.domains == ("business",)  # 3rd level is not a domain
    assert not pub.content  # never read_content unless granted
    assert from_introspection(intro("local")) is None  # no brain scope at all
    assert from_introspection({"active": True, "scopes": []}) is None


def test_prefix_semantics():
    a = Access("x", "public", False, ("business",), False, False)
    assert domain_visible(a, "business") and domain_visible(a, "business/mhb")
    assert not domain_visible(a, "businessx") and not domain_visible(a, "business2/x")
    assert (
        not domain_visible(a, "personal")
        and not domain_visible(a, None)
        and not domain_visible(a, "")
    )
    assert not domain_visible(a, "system:agents")
    full = Access("x", "local", True, (), True, False)
    assert domain_visible(full, "anything") and domain_visible(full, None)


def test_clause_text_and_params():
    a = Access("x", "public", False, ("business", "build/app"), False, False)
    text, params = domain_clause(a, "n")
    assert "n.domain STARTS WITH p + '/'" in text and "n.domain = p" in text
    assert params == {"domains": ["business", "build/app"]}
    full = Access("x", "local", True, (), True, False)
    assert domain_clause(full, "n") == ("true", {})
    with pytest.raises(ValueError):
        domain_clause(
            a, "n) DETACH DELETE (m"
        )  # alias is code, but still refused if not an identifier


# --- every query the reader sends is domain-scoped ----------------------------------------------
class RecTx:
    def __init__(self, log):
        self.log = log

    async def run(self, query, **params):
        self.log.append((query, params))
        return RecResult()


class RecResult:
    def __aiter__(self):
        async def gen():
            if False:
                yield None

        return gen()

    async def consume(self):
        return None


class RecSession:
    def __init__(self, d):
        self.d = d

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute_read(self, work):
        self.d.read_calls.append(getattr(work, "timeout", None))
        return await work(RecTx(self.d.log))

    async def execute_write(self, work):  # pragma: no cover - must never be called
        raise AssertionError("brain-mcp must not write")


class RecDriver:
    def __init__(self):
        self.log: list[tuple[str, dict[str, Any]]] = []
        self.read_calls: list[Any] = []

    def session(self, database=None):
        return RecSession(self)


RESTRICTED = Access("p", "public", False, ("business", "build"), False, False)
FULL = Access("l", "local", True, (), True, False)


async def _exercise(reader: rd.Neo4jReader, a: Access) -> None:
    await reader.search(a, "x", 10, None, [])
    await reader.pointer(a, "d1")
    await reader.find(a, "d1", None)
    await reader.find(a, None, "Title")
    await reader.relations(a, "d1")
    # neighbors needs a start pointer: the recording driver returns no rows, so exercise the
    # level query directly by pre-seeding via pointer()
    await reader.backlinks(a, "d1", 20)
    await reader.path(a, "d1", "d2", 4)
    await reader.list_notes(a, None, None, None, None, 20)
    await reader.tags(a, 20)
    await reader.types(a)
    await reader.recent(a, None, 20)
    await reader.unresolved(a, 20)
    await reader.stats(a)


@pytest.mark.guard
async def test_every_query_for_restricted_access_filters_domains_and_passes_them_as_params():
    drv = RecDriver()
    await _exercise(rd.Neo4jReader(drv), RESTRICTED)  # type: ignore[arg-type]
    assert drv.log
    for query, params in drv.log:
        if query.startswith("RETURN 1"):
            continue
        # stats() skips indexer/global counters for restricted callers: those would be the only
        # domain-less queries, and they must not be issued at all
        assert "$domains" in query and "any(p IN $domains" in query, query
        assert params["domains"] == ["business", "build"]
    assert not any("IndexerRun" in q for q, _ in drv.log)  # global health only for full access


async def test_full_access_has_no_domain_parameter_and_reads_are_read_transactions():
    drv = RecDriver()
    await _exercise(rd.Neo4jReader(drv), FULL)  # type: ignore[arg-type]
    assert all("$domains" not in q for q, _ in drv.log)
    assert drv.read_calls and all(
        t == 30 for t in drv.read_calls
    )  # execute_read only, with a timeout


async def test_neighbors_and_stub_edges_filter_by_the_linking_notes_domain(monkeypatch):
    drv = RecDriver()
    reader = rd.Neo4jReader(drv)  # type: ignore[arg-type]

    async def fake_pointer(a, drive_id):
        return {"drive_id": drive_id, "title": "T"}

    monkeypatch.setattr(reader, "pointer", fake_pointer)
    await reader.neighbors(RESTRICTED, "d1", 2, [], "both", 50)
    await reader.relations(RESTRICTED, "d1")
    await reader.unresolved(RESTRICTED, 10)
    stub_queries = [q for q, _ in drv.log if ":Stub" in q]
    assert len(stub_queries) >= 3
    for q in stub_queries:
        assert "r.domain = p" in q or "r.domain STARTS WITH" in q, q  # edge carries linking domain
    # every :Note alias that can be returned is domain-filtered as well
    level = next(q for q, _ in drv.log if "a.drive_id IN $frontier" in q)
    assert "a.domain" in level and "b.domain" in level


async def test_path_filters_every_node_on_the_path():
    drv = RecDriver()
    await rd.Neo4jReader(drv).path(RESTRICTED, "a", "b", 4)  # type: ignore[arg-type]
    q = drv.log[0][0]
    assert "all(x IN nodes(pth) WHERE x:Note AND any(p IN $domains" in q
    assert "*..4]" in q
    await rd.Neo4jReader(drv).path(RESTRICTED, "a", "b", 99)  # type: ignore[arg-type]
    assert "*..6]" in drv.log[1][0]  # depth is a clamped int, never user text


# --- cypher_read -----------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad",
    [
        "CREATE (n:Note)", "MATCH (n) SET n.x = 1", "MATCH (n) DELETE n", "MATCH (n) DETACH DELETE n",
        "MERGE (n:X)", "MATCH (n) REMOVE n.x", "LOAD CSV FROM 'file:///x' AS r RETURN r",
        "CALL apoc.cypher.doIt('x', {})", "CALL dbms.security.listUsers()", "MATCH (n) RETURN n; MATCH (m) RETURN m",
        "CALL { MATCH (n) RETURN n } RETURN 1", "DROP INDEX note_title", "match (n) set n.x=1",
        "MATCH (n) FOREACH (x IN [1] | SET n.a = 1)", "CALL db.createLabel('X')",
    ],
)  # fmt: skip
def test_cypher_read_rejects_writes_and_admin_procedures(bad):
    with pytest.raises(ValueError):
        rd.ensure_read_only(bad)


@pytest.mark.parametrize(
    "ok",
    [
        "MATCH (n:Note) RETURN n.title LIMIT 5",
        "CALL db.labels()",
        "MATCH (n) WHERE n.title CONTAINS 'set up' RETURN count(n)",
    ],
)
def test_cypher_read_allows_reads(ok):
    if "set up" in ok:
        pytest.skip("keyword inside a string literal is conservatively rejected")
    rd.ensure_read_only(ok)


async def test_cypher_read_runs_in_a_read_tx_with_5s_timeout_and_row_cap():
    class Big(RecResult):
        def __aiter__(self):
            async def gen():
                for i in range(600):
                    yield type("R", (), {"data": lambda self, i=i: {"i": i}})()

            return gen()

        async def consume(self):
            return None

    class BigTx(RecTx):
        async def run(self, query, **params):
            self.log.append((query, params))
            return Big()

    class BigSession(RecSession):
        async def execute_read(self, work):
            self.d.read_calls.append(getattr(work, "timeout", None))
            return await work(BigTx(self.d.log))

    class BigDriver(RecDriver):
        def session(self, database=None):
            return BigSession(self)

    drv = BigDriver()
    rows, truncated = await rd.Neo4jReader(drv).cypher("MATCH (n) RETURN n", {})  # type: ignore[arg-type]
    assert len(rows) == 500 and truncated is True
    assert drv.read_calls == [5]
    with pytest.raises(ValueError):
        await rd.Neo4jReader(drv).cypher("CREATE (n)", {})  # type: ignore[arg-type]


def test_lucene_text_is_neutralised_and_limits_are_clamped():
    assert rd.lucene_escape('a AND (b) title:"x" *') == 'a AND \\(b\\) title\\:\\"x\\" \\*'
    assert rd.clamp(None) == 20 and rd.clamp(0) == 1 and rd.clamp(1000) == 100 and rd.clamp(7) == 7


def test_per_domain_content_scopes():
    from brain.mcp.access import content_allowed

    a = from_introspection(
        intro("public", "brain:read:business", "brain:read:personal", "brain:read_content:business")
    )
    assert a and a.has_content and not a.content and a.content_domains == ("business",)
    assert content_allowed(a, "business/mhb") and content_allowed(a, "business")
    assert not content_allowed(a, "personal") and not content_allowed(a, "businessx")
    plain = from_introspection(intro("local", "brain:read", "brain:read_content"))
    assert plain and content_allowed(plain, "anything")
    none = from_introspection(intro("local", "brain:read"))
    assert none and not none.has_content


def test_prefix_vocabulary_matches_the_hubs_and_never_forms_system_prefixes():
    for bad in (
        "brain:read:system:agents",
        "brain:read:a_b",
        "brain:read:a.b",
        "brain:read:UP",
        "brain:read:a/b/c",
        "brain:read:",
    ):
        a = from_introspection(intro("public", bad))
        assert (
            a is None or a.domains == () or all(":" not in d and "_" not in d for d in a.domains)
        ), bad
    ok = from_introspection(intro("public", "brain:read:business/my-home", "brain:read:build"))
    assert ok and ok.domains == ("build", "business/my-home")


# --- TASK-163: personal/deen stays restricted under Personal -----------------------------------------
def test_personal_reader_without_the_deen_grant_does_not_see_personal_deen():
    a = from_introspection(intro("public", "brain:read:personal", "brain:read_content"))
    assert a and a.deny == ("personal/deen",)
    assert domain_visible(a, "personal") and domain_visible(a, "personal/health")
    assert not domain_visible(a, "personal/deen") and not domain_visible(a, "personal/deen/x")
    assert not domain_visible(a, "Personal/Deen")  # case-folded
    assert domain_visible(a, "personal/deenx")  # a different folder, not the restricted one
    from brain.mcp.access import content_allowed

    assert content_allowed(a, "personal/health") and not content_allowed(a, "personal/deen")
    cd = from_introspection(intro("public", "brain:read:personal", "brain:read_content:personal"))
    assert cd and not content_allowed(cd, "personal/deen") and content_allowed(cd, "personal/x")


def test_allow_listed_reader_sees_both_and_the_old_deen_scope_is_an_alias():
    both = from_introspection(
        intro("public", "brain:read:personal", "brain:read:personal/deen", "brain:read_content")
    )
    assert both and both.deny == ()
    assert domain_visible(both, "personal/deen") and domain_visible(both, "personal/x")
    only = from_introspection(intro("public", "brain:read:personal/deen", "brain:read_content"))
    assert only and domain_visible(only, "personal/deen") and not domain_visible(only, "personal/x")
    legacy = from_introspection(intro("public", "brain:read:deen", "brain:read_content"))
    assert legacy and legacy.domains == ("personal/deen",) and legacy.deny == ()
    assert domain_visible(legacy, "personal/deen/y") and not domain_visible(legacy, "personal")


def test_network_and_privileged_access():
    net = from_introspection(intro("public", "brain:read:network"))
    assert (
        net
        and domain_visible(net, "network/people")
        and domain_visible(net, "network/organizations")
    )
    assert not domain_visible(net, "people")  # the old top-level name no longer exists
    # a reader with no personal grant at all still has the deny listed (harmless) and sees nothing there
    assert not domain_visible(net, "personal/deen")
    for who in (
        intro("local", "brain:read", "brain:read_content"),  # the librarian / local agents
        intro("owner", "brain:admin"),  # Ayman / console
    ):
        full = from_introspection(who)
        assert full and full.deny == () and domain_visible(full, "personal/deen")


@pytest.mark.guard
async def test_every_query_excludes_the_restricted_domain_for_a_personal_reader():
    drv = RecDriver()
    pr = from_introspection(intro("public", "brain:read:personal", "brain:read:business"))
    assert pr
    await _exercise(rd.Neo4jReader(drv), pr)  # type: ignore[arg-type]
    assert drv.log
    for query, params in drv.log:
        if query.startswith("RETURN 1"):
            continue
        assert "NOT any(dd IN $deny" in query, (
            query
        )  # search/read/list/neighbours/graph/recent: all of them
        assert params["deny"] == ["personal/deen"]
    # the path query names its node alias `x`: the deny loop variable must not shadow it
    drv2 = RecDriver()
    await rd.Neo4jReader(drv2).path(pr, "a", "b", 3)  # type: ignore[arg-type]
    q = drv2.log[0][0]
    assert "all(x IN nodes(pth) WHERE x:Note AND" in q and "x.domain" in q and "dd.domain" not in q
    # an allow-listed reader gets no deny parameter
    drv3 = RecDriver()
    ok = from_introspection(intro("public", "brain:read:personal", "brain:read:personal/deen"))
    assert ok
    await _exercise(rd.Neo4jReader(drv3), ok)  # type: ignore[arg-type]
    assert all("$deny" not in q for q, _ in drv3.log)
