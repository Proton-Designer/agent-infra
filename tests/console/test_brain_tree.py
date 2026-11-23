"""TASK-134: the Brain's visible hierarchy (docs/brain-structure.md): real vs virtual hubs, unfiled, system, structural edges, counts."""

from __future__ import annotations

from hub.console import brain_graph as bg
from hub.console import brain_tree as bt


def note(i, domain="", folders=(), type_="note", title=None, hub_level=None, **kw):
    t = title or f"Note {i}"
    return {"id": i, "title": t, "type": type_, "domain": domain, "tags": [], "folder_path": list(folders), "is_hub": hub_level is not None,
            "hub_level": hub_level, "modified": None, "url": None, "superseded": False, **kw}  # fmt: skip


def build(nodes, edges=()):
    return bt.apply(nodes, [{"s": s, "t": t, "rel": r} for s, t, r in edges])


def by_id(nodes):
    return {n["id"]: n for n in nodes}


PB = ("Business", "Business Advisory Playbook")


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
    struct = {(e["s"], e["t"]) for e in edges if e.get("struct")}
    assert struct == {
        ("n0", sub["id"]),
        ("n1", sub["id"]),
        ("n2", sub["id"]),
        (sub["id"], dom["id"]),
    }
    assert all(e["rel"] == "STRUCT" for e in edges if e.get("struct"))


def test_a_real_hub_note_is_used_when_it_exists_and_the_best_connected_wins():
    hubdom = note("hd", "business", ("Business",), "area", "Business - Index", "domain")
    hubsub = note(
        "hs", "business/pb", PB, "area", "Business Advisory Playbook - Index", "subdomain"
    )
    other = note("hs2", "business/pb", PB, "area", "Another - Index", "subdomain")
    a, b = note("a", "business/pb", PB), note("b", "business/pb", PB)
    nodes, edges = build(
        [hubdom, hubsub, other, a, b],
        [("hs", "a", "LINKS_TO"), ("hs", "b", "LINKS_TO"), ("hs", "hd", "PART_OF")],
    )
    n = by_id(nodes)
    assert not any(
        x["id"].startswith("hub:") for x in nodes
    )  # no virtual hub at all: both levels are real notes
    assert (
        n["hd"]["virtual"] is False
        and n["hd"]["hub"] == "domain"
        and n["hs"]["hub"] == "subdomain"
        and n["hs"]["home"] == "hd"
    )
    assert n["a"]["home"] == "hs" and n["b"]["home"] == "hs"
    assert (
        n["hs2"]["hub"] is None and n["hs2"]["home"] == "hs"
    )  # the second hub-like note is just a note under the chosen hub
    struct = {(e["s"], e["t"]) for e in edges if e.get("struct")}
    assert (
        ("hs", "hd") not in struct and ("a", "hs") not in struct and ("b", "hs") not in struct
    )  # a real edge already joins them
    assert ("hs2", "hs") in struct
    assert n["hs"]["count"] == 3 and n["hd"]["count"] == 3  # a, b, hs2


def test_a_real_subdomain_hub_with_a_virtual_domain_hub_and_a_domain_hub_at_the_wrong_level_is_ignored():
    hub = note("hs", "business/pb", PB, "area", "Playbook - Index", "subdomain")
    wrong = note(
        "w", "business/pb", PB, "area", "Wrong - Index", "domain"
    )  # claims domain level but sits in a subdomain
    nodes, _ = build([hub, wrong, note("a", "business/pb", PB)])
    n = by_id(nodes)
    assert n["hub:business"]["virtual"] is True and n["hs"]["home"] == "hub:business"
    assert n["w"]["hub"] is None and n["w"]["home"] == "hs"


def test_notes_without_a_domain_go_to_unfiled_and_system_notes_to_one_system_hub():
    nodes, edges = build(
        [
            note("u1"),
            note("u2"),
            note("s1", "system:agents"),
            note("s2", "system:other"),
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
        n["s1"]["home"] == n["s2"]["home"] == "hub:system"
        and n["hub:system"]["title"] == "System"
        and n["hub:system"]["count"] == 2
    )
    assert n["s1"]["dk"] == "system" and n["u1"]["dk"] == "unfiled" and n["d"]["home"] == "hub:deen"
    assert n["hub:system"]["sk"] is None  # system:* is flat: no subdomain hubs
    assert not any(x["id"].startswith("hub:system/") for x in nodes)


def test_the_folder_decides_when_the_note_has_no_domain_and_a_subdomain_comes_from_the_second_folder():
    nodes, _ = build([note("a", "", ("Build", "Jarvis")), note("b", "", ("Build",))])
    n = by_id(nodes)
    assert n["a"]["home"] == "hub:build/jarvis" and n["b"]["home"] == "hub:build"
    assert n["hub:build/jarvis"]["title"] == "Jarvis" and n["hub:build"]["count"] == 2


def test_notes_directly_in_a_domain_are_homed_on_the_domain_hub_and_concept_hubs_stay_notes():
    concept = note("c", "business/pb", PB, "concept", "Offer design", "concept")
    nodes, edges = build(
        [concept, note("a", "business/pb", PB), note("top", "business", ("Business",))],
        [("c", "a", "LINKS_TO")],
    )
    n = by_id(nodes)
    assert (
        n["top"]["home"] == "hub:business"
        and n["c"]["home"] == "hub:business/pb"
        and n["c"]["hub"] is None
    )  # a concept hub is a note under its subdomain
    assert n["hub:business/pb"]["count"] == 2 and n["hub:business"]["count"] == 3
    assert ("c", "hub:business/pb") in {(e["s"], e["t"]) for e in edges if e.get("struct")}


def test_stubs_are_left_alone_and_the_build_is_deterministic_and_idempotent_on_shape():
    stub = {"id": "stub:x", "title": "X", "stub": True, "type": "unresolved"}
    nodes, edges = build(
        [note("a", "business", ("Business",)), stub], [("a", "stub:x", "LINKS_TO")]
    )
    s = by_id(nodes)["stub:x"]
    assert "home" not in s and "dk" not in s
    assert [e for e in edges if not e.get("struct")] == [
        {"s": "a", "t": "stub:x", "rel": "LINKS_TO"}
    ]
    n2, e2 = build(
        [note("a", "business", ("Business",)), dict(stub)], [("a", "stub:x", "LINKS_TO")]
    )
    assert [x["id"] for x in n2] == [x["id"] for x in nodes] and e2 == edges


def test_shape_graph_adds_the_hierarchy_and_the_new_fields_with_clean_text():
    raw = {
        "nodes": [
            {
                "id": "a",
                "title": "A",
                "type": "note",
                "domain": "business/pb",
                "folder_path": ["Business", "Business Advisory Playbook"],
                "is_hub": False,
                "hub_level": None,
            },
            {
                "id": "i",
                "title": "Business Advisory Playbook - Index",
                "type": "area",
                "domain": "business/pb",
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
    assert n["x"]["hub_level"] is None and n["x"]["is_hub"] is True  # an unknown level is dropped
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
                "domain": "business/pb",
                "folder_path": ["Business", "Business Advisory Playbook"],
            }
        ],
    }
    d = bg.diff(g, bg.shape_graph(raw2))
    assert [x["id"] for x in d["nodes_added"]] == ["b"] and {
        x["id"] for x in d["nodes_changed"]
    } >= {"i", "hub:business"}
    assert any(e["s"] == "b" and e.get("struct") for e in d["edges_added"])
