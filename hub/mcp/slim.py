"""The dearest lists without what an agent would read twice (token count: scripts/tool_tokens.py). Nothing is lost: what is left out is
empty, stands in the same answer already, or is the usual value that the answer's `how` line names. Only for connections that get the
compact form (tools.compacted): programs that ask for the full form, and REST, see the lists as they were."""

from __future__ import annotations

from collections import Counter
from typing import Any

EMPTY = "A field that is not shown is empty or false."
STATES = {"backlog": "submitted", "in_progress": "working", "review": "review", "complete": "completed"}  # fmt: skip
STATE_WORDS = ", ".join(f"{stage}={state}" for stage, state in STATES.items())
TEAM_WORDS = (
    " The team: "  # hub/agents/profile.py: "<role> of the team <name>. The team: <its purpose>"
)


def full(value: Any) -> Any:
    """Without the fields that hold nothing (null, "", [], {} and false), at every depth. A 0 is a number and stays."""
    if isinstance(value, dict):
        kept = {k: full(v) for k, v in value.items()}
        return {k: v for k, v in kept.items() if v is not None and v is not False and v not in ("", [], {})}  # fmt: skip
    return [full(v) for v in value] if isinstance(value, list) else value


def _seconds(at: str) -> str:
    """2027-01-02T11:55:45.225Z -> 2027-01-02T11:55:45Z"""
    return at.split(".", 1)[0] + "Z" if at.endswith("Z") and "." in at else at


def _times(value: Any) -> Any:
    """Hub times to the second, in the fields that hold one."""
    if isinstance(value, dict):
        return {k: _seconds(v) if isinstance(v, str) and (k.endswith("_at") or k in ("at", "since")) else _times(v)
                for k, v in value.items()}  # fmt: skip
    return [_times(v) for v in value] if isinstance(value, list) else value


def cards(tasks: list[dict[str, Any]], now: str) -> dict[str, Any]:
    """{how, now, team_id, tasks} of one team's pipeline."""
    by = Counter(t["created_by"] for t in tasks).most_common(1)
    usual_by = by[0][0] if by and by[0][1] > 1 else None
    out = []
    for card in _times(tasks):
        t = {k: v for k, v in card.items() if k not in ("team_id", "age_s")}
        t["priority"] = t["priority"] or "none"  # none at all is not "normal"
        if t["state"] == STATES.get(t["stage"]):
            del t["state"]
        if t["outcome"] in (None, "completed"):
            del t["outcome"]
        for field, usual in (("priority", "normal"), ("created_by", usual_by), ("updated_at", t["created_at"])):  # fmt: skip
            if t[field] == usual:
                del t[field]
        out.append(full(t))
    how = f"A card not showing it has: priority normal, updated_at=created_at, the state of its stage ({STATE_WORDS}), outcome completed once its stage is complete"
    if usual_by:
        how += f", created_by {usual_by}"
    return {"how": f"{how}. age_s is left out: now - created_at. {EMPTY}", "now": _seconds(now),
            **({"team_id": tasks[0]["team_id"]} if tasks else {}), "tasks": out}  # fmt: skip


def _ctx(ctx: dict[str, Any] | None) -> dict[str, Any] | None:
    """How full its context is: the number and where it is from, without the words made from them for the console."""
    if not ctx:
        return None
    if ctx["pct"] is None:
        return {"tip": ctx["tip"]} if "(not reported yet)" not in ctx["tip"] else None
    return {k: ctx[k] for k in ("pct", "level", "source", "age_s", "stale")}


def _member(m: dict[str, Any], team_id: str) -> dict[str, Any]:
    out = {k: v for k, v in m.items() if k not in ("ctx", "ctx_pct") and not (k == "team_id" and v == team_id)}  # fmt: skip
    if out.get("pipeline_task") == out.get("working_on"):
        out.pop("pipeline_task", None)
    return full(_times({**out, "ctx": _ctx(m["ctx"])}))


def team(info: dict[str, Any]) -> dict[str, Any]:
    """team_info: each member once, and who reports to whom once (parent_agent_id)."""
    t, mine = info["team"], info["my_role"]
    team_id = t["id"]
    rest = {k: v for k, v in t.items() if k not in ("members", "hierarchy", "member_count", "policies")}  # fmt: skip
    role = ("agent_id", "role_title", "role_key", "parent_agent_id")
    return {
        "how": f"{EMPTY} parent_agent_id = whom a member reports to. What it works on is its card; where its card is another, "
        "pipeline_task names it. No ctx = not reported yet.",
        # the policies as they are: there a false is an answer
        "team": {**full(_times(rest)), "policies": t["policies"], "member_count": t["member_count"],
                 "members": [_member(m, team_id) for m in t["members"]]},
        "my_role": mine and full({k: mine[k] for k in role}),
        "open_directives": [
            full({k: v for k, v in _times(d).items() if not (k == "team_id" and v == team_id) and not (k == "overdue_days" and not v)})
            for d in info["open_directives"]
        ],
        "pipeline_counts": info["pipeline_counts"],
    }  # fmt: skip


def agents(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """{how, reach_notes?, agents} of list_agents. The words a sender needs to wake an agent are the same for many but for its name."""
    shape = {r["id"]: r["reach_note"].replace(r["id"], "<id>") for r in rows if r.get("reach_note")}
    many = [note for note, n in Counter(shape.values()).most_common() if n > 1]
    letter = {note: f"note {i + 1}" for i, note in enumerate(many)}
    told: set[str] = set()
    out = []
    for r in rows:
        item = dict(r)
        # the label warns of a name that looks like another's: it goes only where it says the very same as the name itself
        if "label" in r and r["label"] == r["display_name"]:
            del item["label"]
        if r.get("display_name") == r["id"]:
            del item["display_name"]
        if r["id"] in shape:
            item["reach_note"] = letter.get(shape[r["id"]], r["reach_note"])
        who, sep, words = (r.get("purpose") or "").partition(TEAM_WORDS)
        if sep and " of the team " in who:
            team_words = who.rsplit(" of the team ", 1)[1] + sep + words
            if team_words in told:
                item["purpose"] = who
            told.add(team_words)
        out.append(full(_times(item)))
    how = f"{EMPTY} What a team is for stands at its first agent."
    if any("display_name" in r for r in rows):  # agents from outside are never given it
        how += " No display_name = its id; no label = its display_name."
    notes = {name: note for note, name in letter.items()}
    if notes:
        how += " reach_notes: <id> is the agent's own id."
    return {"how": how, **({"reach_notes": notes} if notes else {}), "agents": out}


def rooms(rows: list[dict[str, Any]], *, mine: bool = False) -> dict[str, Any]:
    """{how, rooms} of list_rooms, or of whoami (`mine`: its rooms only, without policies): the kind where its name does not say it."""
    usual: dict[str, Any] = {"role": "member"}
    for field in ("post_policy", "invite_policy"):
        seen = Counter(r[field] for r in rows if field in r).most_common(1)
        if seen and seen[0][1] > 1:
            usual[field] = seen[0][0]
    if not mine:
        usual["member"] = True
    out = []
    for r in rows:
        known = "channel" if (r["name"] or "").startswith("#") else "dm" if r["id"].startswith("dm:") else "group"  # fmt: skip
        item = {k: v for k, v in r.items() if k not in usual or v != usual[k]}
        if r["kind"] == known:
            del item["kind"]
        if not r.get("unread"):
            item.pop("unread", None)
        kept = full(item)
        if r.get("member") is False:  # here a false is not the usual
            kept |= {"member": False, "role": None}
        out.append(kept)
    words = ", ".join(f"{k} {'yes' if v is True else v}" for k, v in usual.items())
    how = f"Not shown on a room: {words}; kind, by its name (#: channel, dm: direct messages, else group)"
    return {"how": how + ("." if mine else ", unread 0, and what is empty."), "rooms": out}
