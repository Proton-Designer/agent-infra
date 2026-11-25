"""TASK-134/136: the Brain's visible hierarchy (docs/brain-structure.md): hub levels from the PART_OF chain, the "<Folder> - Index" title
match, the root, exclusions, real vs virtual hubs, unfiled, system domains, structural edges, counts."""

from __future__ import annotations

from hub.console import brain_graph as bg
from hub.console import brain_tree as bt

PB = ("Business", "Business Advisory Playbook")


def note(i, domain="", folders=(), type_="note", title=None, **kw):
    return {"id": i, "title": title or f"Note {i}", "type": type_, "domain": domain, "tags": [], "folder_path": list(folders),
            "is_hub": False, "hub_level": None, "modified": None, "url": None, "superseded": False, **kw}  # fmt: skip


def build(nodes, edges=()):
    return bt.apply(nodes, [{"s": s, "t": t, "rel": r} for s, t, r in edges])


def by_id(nodes):
    return {n["id"]: n for n in nodes}


def struct(edges):
    return {(e["s"], e["t"]) for e in edges if e.get("struct")}


def test_virtual_hubs_are_made_for_the_folder_levels_and_every_note_is_homed():
    nodes, edges = build(
        [note(f"n{i}", "business/business-advisory-playbook", PB) for i in range(3)]
    )
    n = by_id(nodes)
    dom, sub = n["hub:business"], n["hub:business/business-advisory-playbook"]
    assert (
        dom["virtual"] is True
        and sub["virtual"] is True
        and dom["hub"] == "domain"
        and sub["hub"] == "subdomain"
    )
    assert (
        dom["title"] == "Business" and sub["title"] == "Business Advisory Playbook"
    )  # the folder names as written in Drive
    assert dom["url"] is None and sub["url"] is None  # a virtual hub has no Drive link
    assert (
        all(n[f"n{i}"]["home"] == sub["id"] for i in range(3))
        and sub["home"] == dom["id"]
        and dom["home"] is None
    )
    assert sub["count"] == 3 and dom["count"] == 3 and dom["subs"] == 1
    assert struct(edges) == {
        ("n0", sub["id"]),
        ("n1", sub["id"]),
        ("n2", sub["id"]),
        (sub["id"], dom["id"]),
    }
    assert all(e["rel"] == "STRUCT" for e in edges if e.get("struct"))


def test_the_part_of_chain_decides_the_level_and_a_real_subdomain_hub_replaces_the_virtual_one():
    """TASK-136 #1: the playbook index sits FLAT in Business/ (domain `business`) but is part_of Business - Index: a SUBDOMAIN hub."""
    dom = note("hd", "business", ("Business",), "area", "Business - Index")
    sub = note("hs", "business", ("Business",), "area", "Business Advisory Playbook - Index")
    c = note("c", "business", ("Business",), "concept", "Offer design")
    pbs = [note(f"p{i}", "business/business-advisory-playbook", PB) for i in range(3)]
    nodes, edges = build(
        [dom, sub, c, *pbs],
        [
            ("hs", "hd", "PART_OF"),
            ("c", "hs", "PART_OF"),
            *[("hs", f"p{i}", "LINKS_TO") for i in range(3)],
        ],
    )
    n = by_id(nodes)
    assert (
        n["hd"]["hub"] == "domain"
        and n["hs"]["hub"] == "subdomain"
        and n["hs"]["hub_level"] == "subdomain"
    )
    assert not any(x["id"].startswith("hub:") for x in nodes), (
        "no virtual hub appears beside the real ones"
    )  # it REPLACES hub:business/business-advisory-playbook
    assert (
        n["hs"]["home"] == "hd"
        and n["hs"]["sk"] == "business-advisory-playbook"
        and n["hd"]["dk"] == "business"
    )
    assert all(
        n[f"p{i}"]["home"] == "hs" for i in range(3)
    )  # the notes of that folder land on the real subdomain hub
    assert (
        n["c"]["hub"] is None and n["c"]["hub_level"] == "concept" and n["c"]["home"] == "hs"
    )  # part_of a subdomain hub: a concept hub
    assert n["hs"]["count"] == 4 and n["hd"]["count"] == 4 and n["hd"]["subs"] == 1
    assert ("hs", "hd") not in struct(edges) and ("c", "hs") not in struct(
        edges
    )  # a real part_of already joins them


def test_without_a_chain_the_title_is_matched_to_a_folder_then_the_domain_depth_decides():
    flat = note(
        "hs", "business", ("Business",), "area", "Business Advisory Playbook - Index"
    )  # no part_of yet
    deep = note(
        "x", "business/other", ("Business", "Other"), "area", "Misc - Index"
    )  # no folder called Misc, domain two levels deep
    top = note("y", "ops", ("Ops",), "area", "Ops - Index")  # a top folder
    nodes, _ = build(
        [
            flat,
            deep,
            top,
            note("a", "business/business-advisory-playbook", PB),
            note("o", "ops", ("Ops",)),
        ]
    )
    n = by_id(nodes)
    assert (
        n["hs"]["hub"] == "subdomain" and n["hs"]["home"] == "hub:business"
    )  # titled like the existing subfolder
    assert n["x"]["hub"] == "subdomain"  # last resort: depth 2
    assert n["y"]["hub"] == "domain" and n["y"]["home"] is None
    assert n["a"]["home"] == "hs"


def test_the_root_is_the_top_hub_that_is_not_an_index_and_has_domain_hubs_under_it():
    """TASK-136 #2: Atlas is the centre of the brain; domain hubs are part_of it (real or virtual domain hubs hang on it)."""
    atlas = note("atlas", "inbox", (), "area", "Atlas")
    hubs = [
        note(f"d{i}", t.lower(), (t,), "area", f"{t} - Index")
        for i, t in enumerate(["Business", "Build"])
    ]
    nodes, edges = build(
        [atlas, *hubs, note("u", "people", ("People",))],
        [("d0", "atlas", "PART_OF"), ("d1", "atlas", "PART_OF")],
    )
    n = by_id(nodes)
    assert (
        n["atlas"]["hub"] == "root"
        and n["atlas"]["hub_level"] == "root"
        and n["atlas"]["home"] is None
        and n["atlas"]["virtual"] is False
    )
    assert n["d0"]["hub"] == "domain" and n["d0"]["home"] == "atlas" and n["d1"]["home"] == "atlas"
    assert (
        n["hub:people"]["virtual"] is True and n["hub:people"]["home"] == "atlas"
    )  # a domain with no hub note yet hangs on the root too
    assert ("hub:people", "atlas") in struct(edges) and ("d0", "atlas") not in struct(edges)
    assert n["atlas"]["count"] == 1 and n["atlas"]["subs"] == 3
    # an "- Index" note with two sub hubs under it is a DOMAIN hub, never the root
    dom = note("bd", "business", ("Business",), "area", "Business - Index")
    s1, s2 = (
        note("s1", "business/a", ("Business", "A"), "area", "A - Index"),
        note("s2", "business/b", ("Business", "B"), "area", "B - Index"),
    )
    n2 = by_id(build([dom, s1, s2], [("s1", "bd", "PART_OF"), ("s2", "bd", "PART_OF")])[0])
    assert (
        n2["bd"]["hub"] == "domain"
        and n2["s1"]["hub"] == "subdomain"
        and not any(x.get("hub") == "root" for x in n2.values())
    )


def test_only_real_hubs_count_templates_librarian_notes_and_thin_concepts_are_not_hubs():
    """TASK-136 #3: librarian-state (type area) and note-template (type concept) are not hubs."""
    state = note("st", "system:agents", ("_Agents",), "area", "librarian-state")
    tpl = note("tp", "system:system", ("_System",), "concept", "note-template")
    tpl2 = note("tp2", "x", ("_Private", "Templates"), "concept", "Meeting")
    thin = note(
        "th", "business", ("Business",), "concept", "Thin idea"
    )  # a concept with ONE incoming link
    ok = note("ok", "business", ("Business",), "concept", "Solid idea")  # two incoming links
    person = note("pe", "people", ("People",), "person", "Someone")
    area = note(
        "ar", "business", ("Business",), "area", "Just an area"
    )  # type area alone is not enough
    srcs = [note(f"s{i}", "business", ("Business",)) for i in range(3)]
    edges = [
        ("s0", "th", "LINKS_TO"),
        ("s0", "ok", "LINKS_TO"),
        ("s1", "ok", "LINKS_TO"),
        ("s0", "tp", "LINKS_TO"),
        ("s1", "tp", "LINKS_TO"),
        ("s0", "st", "LINKS_TO"),
        ("s1", "st", "LINKS_TO"),
        ("s0", "tp2", "LINKS_TO"),
        ("s1", "tp2", "LINKS_TO"),
        ("s2", "pe", "LINKS_TO"),
    ]
    nodes, _ = build([state, tpl, tpl2, thin, ok, person, area, *srcs], edges)
    n = by_id(nodes)
    for i in ("st", "tp", "tp2", "th", "pe", "ar"):
        assert n[i]["is_hub"] is False and n[i]["hub_level"] is None and n[i]["hub"] is None, i
    assert n["ok"]["is_hub"] is True and n["ok"]["hub_level"] == "concept"
    assert (
        bt.is_excluded(state)
        and bt.is_excluded(tpl)
        and bt.is_excluded(tpl2)
        and not bt.is_excluded(ok)
    )
    assert not bt.is_excluded(
        note("x", "system:agents", ("_Agents",), "area", "Agents - Index")
    )  # only librarian-* working notes


def test_a_note_that_is_part_of_a_hub_has_it_as_its_home_and_an_entity_under_a_domain_is_still_a_concept():
    dom = note("hd", "build", ("Build",), "area", "Build - Index")
    proj = note(
        "pr", "build", ("Build",), "note", "agent-infra"
    )  # others are part_of it: a hub; part_of the domain hub: a subdomain hub
    kid = note("k", "build", ("Build",), "note", "Agent Hub")  # part_of the project hub
    ent = note(
        "e", "build", ("Build",), "concept", "Some framework"
    )  # an entity hub directly under a domain hub
    nodes, edges = build(
        [dom, proj, kid, ent],
        [("pr", "hd", "PART_OF"), ("k", "pr", "PART_OF"), ("e", "hd", "PART_OF")],
    )
    n = by_id(nodes)
    assert (
        n["pr"]["hub"] == "subdomain" and n["pr"]["home"] == "hd" and n["pr"]["sk"] == "agent-infra"
    )
    assert n["k"]["home"] == "pr" and n["k"]["sk"] == "agent-infra" and n["k"]["hub"] is None
    assert n["e"]["hub_level"] == "concept" and n["e"]["hub"] is None and n["e"]["home"] == "hd"
    assert n["pr"]["count"] == 1 and n["hd"]["count"] == 2  # k under pr; e on the domain hub itself
    assert struct(edges) == set()  # every home link is already a real part_of


def test_notes_without_a_domain_go_to_unfiled_and_system_domains_are_their_own_dimmed_domains():
    nodes, _ = build(
        [
            note("u1"),
            note("u2"),
            note("s1", "system:agents", ("_Agents",)),
            note("s2", "system:other", ("_Other",)),
            note("d", "deen", ("Deen",)),
        ]
    )
    n = by_id(nodes)
    assert (
        n["u1"]["home"] == n["u2"]["home"] == "hub:unfiled"
        and n["hub:unfiled"]["title"] == "Unfiled"
        and n["hub:unfiled"]["count"] == 2
    )
    assert (
        n["s1"]["dk"] == "agents"
        and n["s1"]["home"] == "hub:agents"
        and n["s1"]["sys"] is True
        and n["hub:agents"]["sys"] is True
    )
    assert (
        n["s2"]["dk"] == "other"
        and n["hub:other"]["sys"] is True
        and n["d"]["home"] == "hub:deen"
        and n["d"]["sys"] is False
    )
    assert n["hub:agents"]["title"] == "Agents" and n["hub:agents"]["virtual"] is True


def test_the_folder_decides_when_the_note_has_no_domain_and_stubs_are_left_alone():
    stub = {"id": "stub:x", "title": "X", "stub": True, "type": "unresolved"}
    nodes, edges = build(
        [note("a", "", ("Build", "Jarvis")), note("b", "", ("Build",)), stub],
        [("a", "stub:x", "LINKS_TO")],
    )
    n = by_id(nodes)
    assert (
        n["a"]["home"] == "hub:build/jarvis"
        and n["b"]["home"] == "hub:build"
        and n["hub:build/jarvis"]["title"] == "Jarvis"
    )
    assert "home" not in n["stub:x"] and "dk" not in n["stub:x"]
    assert [e for e in edges if not e.get("struct")] == [
        {"s": "a", "t": "stub:x", "rel": "LINKS_TO"}
    ]


def test_the_real_prod_brain_shape():
    """Regression: the librarian-built hubs as they sit in Drive today (flat per domain folder, chained with part_of)."""
    atlas = note("atlas", "inbox", (), "area", "Atlas")
    doms = {
        k: note(k, k, (k.capitalize(),), "area", f"{k.capitalize()} - Index")
        for k in ("business", "build")
    }
    doms["agents"] = note("agents", "system:agents", ("_Agents",), "area", "Agents - Index")
    doms["system"] = note("system", "system:system", ("_System",), "area", "System - Index")
    sub = note("sub", "business", ("Business",), "area", "Business Advisory Playbook - Index")
    concepts = [
        note(f"c{i}", "business", ("Business",), "concept", f"Concept {i}") for i in range(8)
    ]
    agent_concepts = [
        note(f"ac{i}", "system:agents", ("_Agents",), "concept", f"Agent concept {i}")
        for i in range(3)
    ]
    state = note("state", "system:agents", ("_Agents",), "area", "librarian-state")
    tpl = note("tpl", "system:system", ("_System",), "concept", "note-template")
    ayman = note("ayman", "people", ("People",), "person", "Ayman")
    playbook = [note(f"p{i}", "business/business-advisory-playbook", PB) for i in range(5)]
    edges = (
        [(k, "atlas", "PART_OF") for k in doms]
        + [("sub", "business", "PART_OF")]
        + [(c["id"], "sub", "PART_OF") for c in concepts]
    )
    edges += [(c["id"], "agents", "PART_OF") for c in agent_concepts] + [
        ("sub", f"p{i}", "LINKS_TO") for i in range(5)
    ]
    edges += [
        ("p0", "ayman", "LINKS_TO"),
        ("p1", "ayman", "LINKS_TO"),
        ("p0", "state", "LINKS_TO"),
        ("p1", "state", "LINKS_TO"),
        ("p0", "tpl", "LINKS_TO"),
        ("p1", "tpl", "LINKS_TO"),
    ]
    nodes, _ = build(
        [atlas, *doms.values(), sub, *concepts, *agent_concepts, state, tpl, ayman, *playbook],
        edges,
    )
    n = by_id(nodes)
    assert n["atlas"]["hub"] == "root"
    assert [k for k in doms if n[k]["hub"] == "domain"] == ["business", "build", "agents", "system"]
    assert (
        n["sub"]["hub"] == "subdomain"
        and n["sub"]["home"] == "business"
        and not any(x["id"] == "hub:business/business-advisory-playbook" for x in nodes)
    )
    assert all(
        n[c["id"]]["hub_level"] == "concept" and n[c["id"]]["home"] == "sub" for c in concepts
    )
    assert (
        all(n[c["id"]]["home"] == "agents" for c in agent_concepts)
        and n["agents"]["sys"] is True
        and n["agents"]["dk"] == "agents"
    )
    assert n["state"]["is_hub"] is False and n["tpl"]["is_hub"] is False  # not hubs
    assert n["ayman"]["hub_level"] == "concept" and n["ayman"]["home"] == "hub:people"
    assert n["atlas"]["home"] is None and n["hub:people"]["home"] == "atlas"


def test_shape_graph_adds_the_hierarchy_and_the_new_fields_with_clean_text():
    raw = {
        "nodes": [
            {
                "id": "a",
                "title": "A",
                "type": "note",
                "domain": "business/business-advisory-playbook",
                "folder_path": ["Business", "Business Advisory Playbook"],
                "is_hub": False,
                "hub_level": None,
            },
            {
                "id": "i",
                "title": "Business Advisory Playbook - Index",
                "type": "area",
                "domain": "business/business-advisory-playbook",
                "folder_path": ["Business", "Business Advisory Playbook"],
                "is_hub": True,
                "hub_level": "subdomain",
            },
            {
                "id": "x",
                "title": "Weird",
                "domain": "",
                "folder_path": ["ok", 5, "<b>"],
                "hub_level": "galaxy",
                "is_hub": 1,
            },
        ],
        "edges": [{"s": "i", "t": "a", "rel": "LINKS_TO"}],
        "stubs": [],
    }
    g = bg.shape_graph(raw)
    n = {x["id"]: x for x in g["nodes"]}
    assert (
        n["i"]["hub"] == "subdomain"
        and n["i"]["virtual"] is False
        and n["a"]["home"] == "i"
        and n["hub:business"]["virtual"] is True
    )
    assert (
        n["x"]["hub_level"] is None
    )  # an unknown level is dropped, and the hub-side verdict decides
    assert n["x"]["folder_path"][0] == "ok" and len(n["x"]["folder_path"]) <= 6
    assert (
        any(e.get("struct") for e in g["edges"])
        and {"s": "i", "t": "a", "rel": "LINKS_TO"} in g["edges"]
    )
    # the diff sees a hub's count change when a note arrives
    raw2 = {
        **raw,
        "nodes": raw["nodes"]
        + [
            {
                "id": "b",
                "title": "B",
                "type": "note",
                "domain": "business/business-advisory-playbook",
                "folder_path": ["Business", "Business Advisory Playbook"],
            }
        ],
    }
    d = bg.diff(g, bg.shape_graph(raw2))
    assert [x["id"] for x in d["nodes_added"]] == ["b"] and {
        x["id"] for x in d["nodes_changed"]
    } >= {"i", "hub:business"}
    assert any(e["s"] == "b" and e.get("struct") for e in d["edges_added"])


def test_agents_is_one_folder_per_agent_and_each_folder_is_a_subdomain_anchored_on_its_profile():
    """2026-11-25: Atlas/_Agents has one folder per agent. A system domain's subfolders are subdomains; a note titled like its own
    subfolder (the agent's profile) is that subfolder's hub; a folder without one gets a virtual hub; librarian-* never anchor."""
    spectre = note("sp", "system:agents", ("_Agents", "Spectre"), "agent", "spectre")
    state = note("st", "system:agents", ("_Agents", "Librarian"), "area", "librarian-state")
    lib = note("li", "system:agents", ("_Agents", "Librarian"), "agent", "librarian")
    core = note("co", "system:agents", ("_Agents", "Jarvis", "Memory"), "agent-memory", "Core")
    nodes, _ = build([spectre, state, lib, core])
    b = by_id(nodes)
    assert b["sp"]["hub"] == "subdomain" and not b["sp"].get("virtual")
    assert b["li"]["hub"] == "subdomain" and b["st"]["home"] == "li" and not b["st"].get("hub")
    jarvis = b[b["co"]["home"]]
    assert jarvis["virtual"] and jarvis["title"] == "Jarvis" and jarvis["hub"] == "subdomain"
