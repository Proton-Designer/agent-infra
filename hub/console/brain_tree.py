"""The Brain's visible hierarchy (TASK-134, docs/brain-structure.md): domain hub -> subdomain hub -> notes, with concept/entity hubs
among the notes. Built from the graph snapshot on the hub, so the page only draws and lays out what it is given and the rules are tested.

* A note's domain is the first segment of its `domain` (else the first folder of its path, else it is **Unfiled**); its subdomain is the
  second segment (else the second folder). `system:*` notes go under one small **System** hub.
* A level uses a REAL hub note when one exists (hub_level domain / subdomain, matching the level; the best connected one wins);
  otherwise a VIRTUAL hub (`hub:<domain>[/<sub>]`, labelled with the folder name, no Drive link) is added so the shape shows from day one.
* Every note is homed on its subdomain hub (else its domain hub); a subdomain hub is homed on its domain hub. Each home link becomes
  a structural edge (`struct: true`, rel STRUCT), skipped where a real edge already joins the two.
* Each node gets: dk/dname (domain key and name), sk/sname, home (hub id), hub (domain|subdomain|None), virtual, count (notes under a
  hub). Pure functions, no I/O."""

from __future__ import annotations

import re
from typing import Any

SYSTEM, UNFILED = "system", "unfiled"
STRUCT = "STRUCT"


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.casefold()).strip("-")


def _pretty(key: str) -> str:
    return " ".join(w.capitalize() for w in key.split("-") if w) or key


def place(n: dict[str, Any]) -> tuple[str, str | None, str | None, str | None]:
    """(domain key, subdomain key, domain folder name, subdomain folder name) of a note."""
    dom = n.get("domain") or ""
    folders = [f for f in (n.get("folder_path") or []) if f]
    if dom.startswith("system:") or dom == SYSTEM:
        return SYSTEM, None, "System", None
    segs = [s for s in dom.split("/") if s]
    if segs:
        dk, sk = slug(segs[0]) or UNFILED, (slug(segs[1]) if len(segs) > 1 else None) or None
    elif folders:
        dk, sk = (
            slug(folders[0]) or UNFILED,
            (slug(folders[1]) if len(folders) > 1 else None) or None,
        )
    else:
        return UNFILED, None, "Unfiled", None
    dname = folders[0] if folders and slug(folders[0]) == dk else None
    sname = folders[1] if len(folders) > 1 and sk and slug(folders[1]) == sk else None
    return dk, sk, dname, sname


def apply(
    nodes: list[dict[str, Any]], edges: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Annotate `nodes` in place and return (nodes + virtual hubs, edges + structural edges). Stubs are left alone."""
    notes = [n for n in nodes if not n.get("stub")]
    degree: dict[str, int] = {}
    existing: set[tuple[str, str]] = set()
    for e in edges:
        degree[e["s"]] = degree.get(e["s"], 0) + 1
        degree[e["t"]] = degree.get(e["t"], 0) + 1
        existing.add((e["s"], e["t"]))
        existing.add((e["t"], e["s"]))
    names: dict[str, str] = {}  # domain key / "dk/sk" -> the folder name as written in Drive
    where: dict[str, tuple[str, str | None]] = {}
    for n in notes:
        dk, sk, dname, sname = place(n)
        where[n["id"]] = (dk, sk)
        if dname:
            names.setdefault(dk, dname)
        if sname and sk:
            names.setdefault(f"{dk}/{sk}", sname)

    def label(dk: str, sk: str | None) -> str:
        if sk is None:
            return names.get(dk) or {SYSTEM: "System", UNFILED: "Unfiled"}.get(dk) or _pretty(dk)
        return names.get(f"{dk}/{sk}") or _pretty(sk)

    # the real hub notes: the best connected one per level wins
    best: dict[str, dict[str, Any]] = {}
    for n in notes:
        level = n.get("hub_level")
        dk, sk = where[n["id"]]
        if level not in ("domain", "subdomain") or dk in (SYSTEM, UNFILED):
            continue
        if (level == "subdomain") != (sk is not None):
            continue  # a subdomain hub must sit in a subdomain, a domain hub at domain level
        key = dk if level == "domain" else f"{dk}/{sk}"
        cur = best.get(key)
        if cur is None or (degree.get(n["id"], 0), n["title"]) > (
            degree.get(cur["id"], 0),
            cur["title"],
        ):
            best[key] = n

    hubs: dict[str, dict[str, Any]] = {}  # hub key -> hub node (real note or virtual dict)

    def hub_for(dk: str, sk: str | None) -> dict[str, Any]:
        key = dk if sk is None else f"{dk}/{sk}"
        if key in hubs:
            return hubs[key]
        real = best.get(key)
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
        h.update(dk=dk, dname=label(dk, None), sk=sk, sname=label(dk, sk) if sk else None, count=0)
        hubs[key] = h
        return h

    struct: list[dict[str, Any]] = []

    def link(src: str, dst: str) -> None:
        if src != dst and (src, dst) not in existing:
            existing.add((src, dst))
            existing.add((dst, src))
            struct.append({"s": src, "t": dst, "rel": STRUCT, "struct": True})

    hub_ids = {id(h) for h in best.values()}
    for n in notes:  # first pass: every note, so each level's hub exists
        dk, sk = where[n["id"]]
        if id(n) in hub_ids and (
            (n["hub_level"] == "domain" and sk is None)
            or (n["hub_level"] == "subdomain" and sk is not None)
        ):
            hub_for(dk, None if n["hub_level"] == "domain" else sk)
    for n in notes:
        dk, sk = where[n["id"]]
        n.setdefault("dk", dk)
        n.setdefault("dname", label(dk, None))
        n.setdefault("sk", sk)
        n.setdefault("sname", label(dk, sk) if sk else None)
        n.setdefault("virtual", False)
        n.setdefault("hub", None)
        if n.get("hub"):  # a real hub chosen above: homed one level up
            if n["hub"] == "subdomain":
                n["home"] = hub_for(dk, None)["id"]
                link(n["id"], n["home"])
            else:
                n["home"] = None
            continue
        home = hub_for(dk, sk)
        n["home"] = home["id"]
        link(n["id"], home["id"])
        if (
            sk is not None
        ):  # make sure the parent domain hub exists and the subdomain hub is homed on it
            parent = hub_for(dk, None)
            if home.get("home") is None:
                home["home"] = parent["id"]
                link(home["id"], parent["id"])
    for h in hubs.values():
        h.setdefault("home", None)
    # counts: notes homed on a hub, plus (for a domain hub) those on its subdomain hubs
    own: dict[str, int] = {}
    for n in notes:
        if n.get("home") and not n.get("hub"):
            own[n["home"]] = own.get(n["home"], 0) + 1
    for h in hubs.values():
        h["count"] = own.get(h["id"], 0)
    for h in hubs.values():
        if h["hub"] == "subdomain" and h.get("home"):
            parent = next((x for x in hubs.values() if x["id"] == h["home"]), None)
            if parent is not None:
                parent["count"] += h["count"]
                parent["subs"] = parent.get("subs", 0) + 1
    return nodes, edges + struct
