"""The Brain's visible hierarchy (TASK-134/136, docs/brain-structure.md): ROOT -> domain hub -> subdomain hub -> notes, with concept and
entity hubs among the notes. Built from the graph snapshot on the hub, so the page only draws and lays out what it is given and the
rules are tested.

Which notes are hubs, and at which level (TASK-136, from the real librarian-built Brain, where all hub notes live FLAT in their domain
folder and the chain is expressed with `relations: part_of`):
* A note is a hub candidate when other notes are PART_OF it, or it is titled `<X> - Index`, or it is a concept/person/company note with
  2+ incoming links. Templates (`template` in the title or a folder name) and `_Agents/Librarian/librarian-*` working notes are never hubs.
  A system domain (`_Agents`) has subdomains too: one folder per agent, anchored on the note titled like the folder (its profile).
* The level comes from the PART_OF chain first: a top hub (no hub above it) that is not titled `- Index` and has 2+ hubs under it is the
  ROOT (Atlas); a hub part_of the root is a domain hub, part_of a domain hub a subdomain hub, part_of a subdomain hub a concept hub
  (a concept/person/company note is always a concept hub). Then the `<Folder name> - Index` title against the folders that exist
  (a note titled like a subfolder is that subdomain's hub even though it sits flat in the parent folder). Only then the domain depth.
* A domain is the first segment of a note's `domain` (else its first folder, else it is **Unfiled**); `system:<x>` is the domain `x`
  (flagged `sys`, dimmed by the page); the subdomain is the second segment (else the second folder). A real hub note REPLACES the virtual
  hub (`hub:<domain>[/<sub>]`, folder name, no Drive link) of its level; levels without one get a virtual hub so the shape shows.
* Every note is homed on the hub it is PART_OF, else on its subdomain hub (else its domain hub); a subdomain hub on its domain hub; a
  domain hub on the root when there is one. Each home link becomes a structural edge (`struct: true`, rel STRUCT), skipped where a real
  edge already joins the two.
Each node gets dk/dname, sk/sname, home, hub (root|domain|subdomain|None), virtual, sys, count (notes under a hub). Pure functions."""

from __future__ import annotations

import re
from typing import Any

UNFILED = "unfiled"
STRUCT = "STRUCT"
ENTITY = ("concept", "person", "company")
INDEX_SUFFIX = " - Index"
CHILD_LEVEL = {
    "root": "domain",
    "domain": "subdomain",
    "subdomain": "concept",
    "concept": "concept",
}


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.casefold()).strip("-")


def _pretty(key: str) -> str:
    return " ".join(w.capitalize() for w in key.split("-") if w) or key


def _base(title: str) -> str:
    return title[: -len(INDEX_SUFFIX)] if title.endswith(INDEX_SUFFIX) else title


def place(n: dict[str, Any]) -> tuple[str, str | None, str | None, str | None, bool]:
    """(domain key, subdomain key, domain folder name, subdomain folder name, system?) of a note, from its domain / folders."""
    dom = n.get("domain") or ""
    folders = [f for f in (n.get("folder_path") or []) if f]
    if dom.startswith("system:"):
        key = slug(dom[len("system:") :]) or "system"
        # a system folder's subfolders are its subdomains too (Ayman 2026-11-25: _Agents is one folder per agent)
        sk = slug(folders[1]) if len(folders) > 1 else None
        return (
            key,
            sk or None,
            folders[0].lstrip("_").capitalize() if folders else None,
            (folders[1] if sk else None),
            True,
        )
    segs = [s for s in dom.split("/") if s]
    if segs:
        dk, sk = slug(segs[0]) or UNFILED, (slug(segs[1]) if len(segs) > 1 else None) or None
    elif folders:
        dk, sk = (
            slug(folders[0]) or UNFILED,
            (slug(folders[1]) if len(folders) > 1 else None) or None,
        )
    else:
        return UNFILED, None, "Unfiled", None, False
    dname = folders[0] if folders and slug(folders[0]) == dk else None
    sname = folders[1] if len(folders) > 1 and sk and slug(folders[1]) == sk else None
    return dk, sk, dname, sname, False


def is_excluded(n: dict[str, Any]) -> bool:
    """Never a hub: templates, and the librarian's own working notes in _Agents."""
    folders = [f.casefold() for f in (n.get("folder_path") or [])]
    title = str(n.get("title") or "").casefold()
    if "template" in title or any("template" in f for f in folders):
        return True
    return "_agents" in folders and title.startswith("librarian-")


def classify(notes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> dict[str, str]:
    """id -> hub level (root | domain | subdomain | concept) for every hub; non-hubs are absent."""
    ids = {n["id"] for n in notes}
    by_id = {n["id"]: n for n in notes}
    parts: dict[str, set[str]] = {}  # parent -> children, from PART_OF edges
    incoming: dict[str, set[str]] = {}
    for e in edges:
        if e["s"] in ids and e["t"] in ids and e["s"] != e["t"]:
            incoming.setdefault(e["t"], set()).add(e["s"])
            if e["rel"] == "PART_OF":
                parts.setdefault(e["t"], set()).add(e["s"])
    cand: set[str] = set()
    for n in notes:
        if is_excluded(n):
            continue
        t = str(n.get("type") or "")
        if (
            parts.get(n["id"])
            or str(n["title"]).endswith(INDEX_SUFFIX)
            or (t in ENTITY and len(incoming.get(n["id"], ())) >= 2)
        ):
            cand.add(n["id"])
    for p_, kids_ in list(
        parts.items()
    ):  # an entity note the librarian put under a hub (part_of) is a concept hub, whatever links it has
        if p_ in cand:
            for k_ in kids_:
                if str(by_id[k_].get("type") or "") in ENTITY and not is_excluded(by_id[k_]):
                    cand.add(k_)
    parent: dict[str, str] = {}
    for c in sorted(cand, key=lambda i: by_id[i]["title"]):
        ups = sorted(
            (p for p in ids if c in parts.get(p, ()) and p in cand), key=lambda i: by_id[i]["title"]
        )
        if ups:
            parent[c] = ups[0]
    kids: dict[str, list[str]] = {}
    for c, p in parent.items():
        kids.setdefault(p, []).append(c)
    top = [c for c in cand if c not in parent]
    levels: dict[str, str] = {}
    folder_pairs = {
        (slug(f[0]), slug(f[1])) for f in (n.get("folder_path") or [] for n in notes) if len(f) > 1
    }
    folders_top = {slug(f[0]) for f in (n.get("folder_path") or [] for n in notes) if f}
    root = None
    for c in sorted(top, key=lambda i: (-len(kids.get(i, ())), by_id[i]["title"])):
        n = by_id[c]
        if (
            root is None
            and not str(n["title"]).endswith(INDEX_SUFFIX)
            and len(kids.get(c, ())) >= 2
            and str(n.get("type")) not in ENTITY
        ):
            root = c
            levels[c] = "root"
    for c in top:
        if c in levels:
            continue
        n = by_id[c]
        title, t = str(n["title"]), str(n.get("type") or "")
        if t in ENTITY:
            levels[c] = "concept"
        elif title.endswith(INDEX_SUFFIX):
            b = slug(_base(title))
            if any(b == sub for _, sub in folder_pairs):
                levels[c] = (
                    "subdomain"  # titled like an existing subfolder: that subdomain's hub, although it sits flat in the parent folder
                )
            elif b in folders_top:
                levels[c] = "domain"
            else:  # last resort: how deep the note's own domain goes
                depth = len([s for s in str(n.get("domain") or "").split("/") if s])
                levels[c] = "subdomain" if depth >= 2 else "domain"
        else:
            levels[c] = "domain" if kids.get(c) else "concept"
    frontier = [c for c in levels]
    while frontier:
        nxt = []
        for p in frontier:
            for c in kids.get(p, ()):
                if c in levels:
                    continue
                levels[c] = (
                    "concept" if str(by_id[c].get("type")) in ENTITY else CHILD_LEVEL[levels[p]]
                )
                nxt.append(c)
        frontier = nxt
    for c in (
        cand
    ):  # a cycle (a part_of b part_of a) leaves its members without a level: treat them as concepts
        levels.setdefault(c, "concept")
    return levels


def apply(
    nodes: list[dict[str, Any]], edges: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Annotate `nodes` in place and return (nodes + virtual hubs, edges + structural edges). Stubs are left alone."""
    notes = [n for n in nodes if not n.get("stub")]
    real_edges = [e for e in edges if not e.get("struct")]
    levels = classify(notes, real_edges)
    degree: dict[str, int] = {}
    existing: set[tuple[str, str]] = set()
    for e in edges:
        degree[e["s"]] = degree.get(e["s"], 0) + 1
        degree[e["t"]] = degree.get(e["t"], 0) + 1
        existing.add((e["s"], e["t"]))
        existing.add((e["t"], e["s"]))
    for n in notes:  # the final verdict replaces the brain-side hint
        lvl = levels.get(n["id"])
        n["is_hub"] = lvl is not None
        n["hub_level"] = lvl
    where: dict[str, tuple[str, str | None, bool]] = {}
    names: dict[str, str] = {}  # domain key / "dk/sk" -> the folder name as written in Drive
    for n in notes:
        dk, sk, dname, sname, sysd = place(n)
        where[n["id"]] = (dk, sk, sysd)
        if dname:
            names.setdefault(dk, dname)
        if sname and sk:
            names.setdefault(f"{dk}/{sk}", sname)

    def label(dk: str, sk: str | None) -> str:
        if sk is None:
            return names.get(dk) or {UNFILED: "Unfiled"}.get(dk) or _pretty(dk)
        return names.get(f"{dk}/{sk}") or _pretty(sk)

    # the real hub notes: domain hub keyed by its title, subdomain hub by title under the domain of its chain parent (else folder match)
    root = next((n for n in notes if levels.get(n["id"]) == "root"), None)
    real_dom: dict[str, dict[str, Any]] = {}
    for n in notes:
        if levels.get(n["id"]) == "domain":
            dk = slug(_base(n["title"]))
            cur = real_dom.get(dk)
            if cur is None or (degree.get(n["id"], 0), n["title"]) > (
                degree.get(cur["id"], 0),
                cur["title"],
            ):
                real_dom[dk] = n
    dom_of_hub = {n["id"]: dk for dk, n in real_dom.items()}
    chain_up: dict[str, str] = {}
    for e in real_edges:
        if e["rel"] == "PART_OF":
            chain_up.setdefault(e["s"], e["t"])
    first_folder: dict[str, str] = {}  # subfolder slug -> the domain key whose folder holds it
    for n in notes:
        dk, sk, _ = where[n["id"]]
        if sk:
            first_folder.setdefault(sk, dk)
    real_sub: dict[tuple[str, str], dict[str, Any]] = {}
    for n in notes:
        if levels.get(n["id"]) != "subdomain":
            continue
        sk = slug(_base(n["title"]))
        up = chain_up.get(n["id"])
        dk = dom_of_hub.get(up) if up else None
        if dk is None:
            dk = first_folder.get(sk) or where[n["id"]][0]
        cur = real_sub.get((dk, sk))
        if cur is None or (degree.get(n["id"], 0), n["title"]) > (
            degree.get(cur["id"], 0),
            cur["title"],
        ):
            real_sub[(dk, sk)] = n

    # a note sitting IN a subfolder and titled like it (`_Agents/Spectre/spectre`, `_Agents/Cloud assistant connectors/Cloud assistant
    # connectors`) is that subfolder's hub, whatever level its links gave it, unless a real subdomain hub already took the slot
    for n in notes:
        dk, sk, _ = where[n["id"]]
        if sk and (dk, sk) not in real_sub and not is_excluded(n) and slug(_base(n["title"])) == sk:
            real_sub[(dk, sk)] = n

    hubs: dict[str, dict[str, Any]] = {}

    def hub_for(dk: str, sk: str | None, sysd: bool = False) -> dict[str, Any]:
        key = dk if sk is None else f"{dk}/{sk}"
        if key in hubs:
            return hubs[key]
        real = real_dom.get(dk) if sk is None else real_sub.get((dk, sk))
        if real is not None:
            h = real
            h["hub"], h["virtual"] = "domain" if sk is None else "subdomain", False
        else:
            h = {
                "id": f"hub:{key}", "title": label(dk, sk), "type": "hub", "domain": dk if sk is None else key, "tags": [], "modified": None,
                "url": None, "superseded": False, "folder_path": [], "is_hub": True, "hub_level": "domain" if sk is None else "subdomain",
                "hub": "domain" if sk is None else "subdomain", "virtual": True,
            }  # fmt: skip
            nodes.append(h)
        h.update(
            dk=dk,
            dname=label(dk, None)
            if sk
            else (label(dk, None) if h["virtual"] else _base(h["title"])),
            sk=sk,
            sname=label(dk, sk) if sk else None,
            count=0,
            sys=sysd,
        )
        hubs[key] = h
        return h

    struct: list[dict[str, Any]] = []

    def link(src: str, dst: str) -> None:
        if src != dst and (src, dst) not in existing:
            existing.add((src, dst))
            existing.add((dst, src))
            struct.append({"s": src, "t": dst, "rel": STRUCT, "struct": True})

    if root is not None:
        root.update(
            hub="root",
            virtual=False,
            dk="root",
            dname=root["title"],
            sk=None,
            sname=None,
            home=None,
            count=0,
            sys=False,
        )
    sys_dom = {where[n["id"]][0] for n in notes if where[n["id"]][2]}
    for (
        dk
    ) in real_dom:  # real domain / subdomain hubs exist even when no ordinary note sits in them
        hub_for(dk, None, dk in sys_dom)
    for dk, sk in real_sub:
        hub_for(dk, None, dk in sys_dom)
        hub_for(dk, sk, dk in sys_dom)
    tree_ids = {id(n) for n in list(real_dom.values()) + list(real_sub.values())} | (
        {id(root)} if root is not None else set()
    )
    for n in notes:
        if id(n) in tree_ids:
            continue
        dk, sk, sysd = where[n["id"]]
        n.setdefault("dk", dk)
        n.setdefault("dname", label(dk, None))
        n.setdefault("sk", sk)
        n.setdefault("sname", label(dk, sk) if sk else None)
        n.setdefault("virtual", False)
        n.setdefault("hub", None)
        n["sys"] = sysd
    # homes: a real hub sits under the hub it is part_of / its domain; everything else under the hub it is part_of, else its place
    by_id = {n["id"]: n for n in notes}
    for (dk, _sk), h in real_sub.items():
        h["home"] = hub_for(dk, None)["id"]
    for h in real_dom.values():
        h["home"] = root["id"] if root is not None else None
    for n in notes:
        if id(n) in tree_ids:
            continue
        dk, sk, sysd = where[n["id"]]
        pref = None
        for e in real_edges:  # the deepest tree hub this note is PART_OF
            if e["s"] == n["id"] and e["rel"] == "PART_OF":
                t = by_id.get(e["t"])
                if (
                    t is not None
                    and id(t) in tree_ids
                    and t is not root
                    and (pref is None or t["hub"] == "subdomain")
                ):
                    pref = t
        if pref is not None:
            n["home"] = pref["id"]
            n["dk"], n["dname"] = pref["dk"], pref["dname"]
            if pref["hub"] == "subdomain":
                n["sk"], n["sname"] = pref["sk"], pref["sname"]
            else:
                n["sk"], n["sname"] = None, None
            continue
        n["home"] = hub_for(dk, sk, sysd)["id"]
        if sk is not None:
            hub_for(dk, None, sysd)
    for h in list(
        hubs.values()
    ):  # every virtual hub is homed too (a subdomain on its domain, a domain on the root)
        if h.get("home") is None and h is not root:
            if h["hub"] == "subdomain":
                h["home"] = hub_for(h["dk"], None, h["sys"])["id"]
            elif root is not None:
                h["home"] = root["id"]
        h.setdefault("home", None)
    for h in hubs.values():
        if h.get("home"):
            link(h["id"], h["home"])
    for n in notes:
        if id(n) not in tree_ids and n.get("home"):
            link(n["id"], n["home"])
    # counts: notes homed on a hub, plus those under its subdomain hubs; the root counts everything below it
    own: dict[str, int] = {}
    for n in notes:
        if n.get("home") and id(n) not in tree_ids:
            own[n["home"]] = own.get(n["home"], 0) + 1
    for h in hubs.values():
        h["count"] = own.get(h["id"], 0)
    for h in list(hubs.values()):
        if h["hub"] == "subdomain" and h.get("home") in {x["id"] for x in hubs.values()}:
            parent = next(x for x in hubs.values() if x["id"] == h["home"])
            parent["count"] += h["count"]
            parent["subs"] = parent.get("subs", 0) + 1
    if root is not None:
        root["count"] = sum(h["count"] for h in hubs.values() if h["hub"] == "domain")
        root["subs"] = sum(1 for h in hubs.values() if h["hub"] == "domain")
    return nodes, edges + struct
