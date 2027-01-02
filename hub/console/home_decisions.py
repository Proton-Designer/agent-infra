"""NEW-HOME: what waits for Ayman, in two lists that never share an item. Routing: who should take a thing (a project nobody
owns, a pad item Haiku is not sure of, a note from a source that waits for a first yes). Decision board: every other row that
needs an answer, most urgent first. Nothing here acts: each button posts to a route that was already there."""

from __future__ import annotations

from typing import Any

from hub.console import home_next_view as view
from hub.console.stream_view import likely, tidy
from hub.console.text import clean

NEWS_LINES = 10
NUMBERS = ("No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten")


def headline(decisions: int, routing: int) -> str:
    if not decisions:
        return "Only routing is waiting for you." if routing else "Nothing is waiting for you."
    n = NUMBERS[decisions] if decisions < len(NUMBERS) else str(decisions)
    return f"{n} decision{' is' if decisions == 1 else 's are'} waiting for you."


def news_lines(news: dict[str, Any] | None) -> list[list[dict[str, Any]]]:
    """The two moving lines under the headline: the day's picks, most important first, none from the quiet section."""
    rows = [x for x in (news or {}).get("rows", []) if x["section"] != "quiet"]
    rows = sorted(rows, key=lambda x: x["rank"])[:NEWS_LINES]
    return [line for line in (rows[0::2], rows[1::2]) if line]


def _urgency(r: dict[str, Any]) -> tuple[int, int]:
    return (0 if r["kind"] == "Sign in" else 1, 0 if r.get("due") and r["due"].get("now") else 1)


async def _decision(v: view.Ctx, r: dict[str, Any]) -> dict[str, Any]:
    """One row of the board: the question whole, one line why, and the buttons its kind allows."""
    row = r.get("row")
    out = r | {"title": tidy(r["title"]), "why": "", "holds": "", "choices": [], "act": []}
    if not row:
        return out
    x = await view.ask_panel(v, r["key"])
    if x.get("gone"):
        return out
    if row["type"] == "ask":
        ask = row["ask"]
        out["holds"] = clean(ask["card"], 120) if ask.get("card") else ""
        out["why"] = next(iter(x["points"]), "") or x.get("late") or x["otherwise"]
        out["choices"] = [] if ask.get("late") else x["choices"]
    elif row["type"] == "task":
        out["why"] = clean(row["why"], 200) if row.get("why") and row["why"] not in r["title"] else x["otherwise"]  # fmt: skip
        # only what needs no words of his: to send something back he has to say why, in the panel
        out["act"] = [c for c in x["choices"] if c["action"] in ("approve", "done")]
    else:
        out["why"] = x.get("otherwise", "")
    return out


async def _assign(v: view.Ctx, r: dict[str, Any]) -> dict[str, Any]:
    x = await view.ask_panel(v, r["key"])
    p = r["project"]
    # the same people as the phone offers, from the same function
    who = likely(x | {"menu": r["menu"]}, {t["name"] for t in view.team_cards(v) if t["word"] == "Idle"})  # fmt: skip
    top = who[0] if who and who[0]["sure"] else None
    return {
        "kind": "project", "id": r["id"], "key": r["key"], "project": p.id, "title": tidy(r["title"]), "sent": r["sent"],
        "source": ("No project yet · " if r["project_name"] == "No project yet" else "")
        + ("from the sorter" if p.found_by == "sorter" else "a new project"),
        "why": clean(p.why, 200) if p.why else "Nobody owns it, so nobody starts on it.",
        "to": top["name"] if top else "", "owner": top["key"] if top else "",
        "offers": [] if top else who,
        "menu": r["menu"] | {"label": "Change" if top else "Someone else" if who else "Choose", "none": False},
    }  # fmt: skip


def pad_items(notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for n in notes:
        source = f"From {n['source']}" if n["source"] else "Scratch pad"
        sent = n["sent"]
        if n["state"] == "held" and n["source"]:
            out.append(
                {"kind": "held", "id": n["id"], "source": source, "sent": sent, "title": n["short"], "why": "It goes nowhere until you approve it.", "to": ""}
            )  # fmt: skip
        for r in n["routes"]:
            if r["state"] == "ask":
                key, name = next(iter(r["guesses"]), ("", ""))
                out.append(
                    {"kind": "route", "id": r["id"], "source": source, "sent": sent, "title": r["title"],
                     "why": r["why"] or "Haiku is not sure who should take it.", "to": name, "owner": key, "chosen": r["chosen"]}
                )  # fmt: skip
    return out


async def lists(
    v: view.Ctx, ask: list[dict[str, Any]], pad: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(the decision board, routing). `ask` = stream_view's rows that need an answer."""
    decisions = [await _decision(v, r) for r in sorted(ask, key=_urgency) if r["kind"] != "Assign"]
    routing = [await _assign(v, r) for r in ask if r["kind"] == "Assign"]
    return decisions, routing + pad_items(pad["notes"])
