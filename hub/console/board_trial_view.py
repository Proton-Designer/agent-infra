"""What the Trial tab shows (hub/console/board_trial_router.py). Reads only.

Summaries, reasons, senders, chat and project names are outside words: cut and cleaned here, escaped by the template."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from hub.board import Board
from hub.console import board_owners_view as owners_view
from hub.console import board_settings_view as settings_view
from hub.console.text import clean
from hub.domains import service as domains
from hub.sorter import learning, trial

WINDOWS = {"7": "Last 7 days", "30": "Last 30 days", "": "All kept"}
SHOW_WORDS = {"open": "To check", "marked": "Checked", "all": "All"}
ENOUGH, GOOD = 20, 0.9  # under these, switching a domain on asks once
MODE_WORDS = {
    "off": "Off: nothing new is read or sorted.",
    "shadow": "Trial: nothing is made or sent. Below is what it would do.",
    "on": "On: what is sorted becomes projects.",
}
FAILED = {
    "limit": "the plan’s limit", "offline": "no connection", "crash": "the session broke off",
    "timeout": "it took too long", "signed_out": "signed out", "lease": "it did not come back",
    "off": "sorting was switched off",
}  # fmt: skip
EMPTY = {
    "open": "Nothing to check.",
    "marked": "You haven’t checked anything yet.",
    "all": "Nothing has been sorted yet.",
}


@dataclass(frozen=True)
class State:
    """What he is looking at; it goes back with every press."""

    show: str = "open"
    domain: str = ""
    days: str = ""
    before: str = ""

    @classmethod
    def of(cls, show: str = "", domain: str = "", days: str = "", before: str = "") -> State:
        return cls(
            show if show in trial.SHOWS else "open",
            domain,
            days if days in WINDOWS else "",
            before,
        )

    def vals(self, **more: str) -> dict[str, str]:
        return {
            "show": self.show,
            "domain": self.domain,
            "days": self.days,
            "before": self.before,
        } | more


def percent(c: trial.Count) -> str:
    return "–" if c.share is None else f"{int(c.share * 100)}%"


def doubt(c: trial.Count) -> str:
    """Why switching this one on is asked about, "" when it need not be."""
    if not c.marked:
        return "Nothing marked yet."
    if c.marked < ENOUGH:
        return f"Only {c.marked} marked, {c.right} right."
    if c.right < GOOD * c.marked:
        return f"{c.marked} marked, only {c.right} right ({percent(c)})."
    return ""


def _many(n: int, one: str) -> str:
    return f"{n:,} {one}{'' if n == 1 else 's'}"


def _spell(s: trial.Spell) -> str:
    if not s.sessions and not s.failed:
        return "no session"
    time = f"{round(s.seconds)} s" if s.seconds < 120 else f"{round(s.seconds / 60):,} min"
    out = (
        f"{_many(s.sessions, 'session')} for {_many(s.conversations, 'conversation')},"
        f" {s.tokens_in:,} tokens in and {s.tokens_out:,} out, {time}"
    )
    if s.failed:
        why = ", ".join(f"{n} {FAILED.get(code, clean(code, 20) or 'unknown')}" for code, n in s.failed)  # fmt: skip
        out += f". {sum(n for _, n in s.failed)} failed ({why})"
    return out


async def page(board: Board, now: datetime, state: State, keep: str = "") -> dict[str, Any]:
    sorting = await settings_view.sorting(board)
    everything = await trial.accuracy(board.db, now, None)
    shown = await trial.accuracy(board.db, now, int(state.days)) if state.days else everything
    got = await trial.results(
        board.db,
        now,
        show=state.show,
        domain=state.domain,
        before=state.before,
        keep=keep,
        owners_on=await board.owners.mode() == "on",
    )
    spent = await trial.spent(board.db, now, board.facts.tz)
    async with board.db.read() as c:
        tree = await domains.tree(c)
        choices = await domains.choices(c, now)
    of = {d.id: d for d in tree}

    rows = []
    for r in shown.rows:
        d = of.get(r.key)
        row: dict[str, Any] = {
            "key": r.key, "name": clean(r.name, 130), "sorted": r.sorted, "marked": r.marked,
            "right": r.right, "share": percent(r), "switch": d is not None,
        }  # fmt: skip
        if d:
            row |= {
                "auto": d.auto,
                "part": d.parent_id is not None,
                "owner": ", ".join(owners_view.names(d.owners, choices)),
            }
        rows.append(row)

    paths = [(d.id, clean(d.path, 130)) for d in tree]
    out = []
    for r in got.rows:
        sorted_to = r.domain_id if r.verdict in ("task", "context") else None
        out.append(
            {
                "id": r.id,
                "source": clean(r.source, 120),
                "sender": clean(r.sender, 120),
                "summary": clean(r.summary, 160),
                "why": clean(r.why, 120),
                "at": r.at,
                "sure": r.sure,
                "verdict": r.verdict,
                "domain": clean(r.domain, 130),
                "project": clean(r.project, 60),
                "new": r.new,
                "would": clean(r.would, 600),
                "categories": [
                    (clean(n, 60), owners_view.EFFECT_WORDS.get(e, "")) for n, e in r.categories
                ],
                "mark": r.mark,
                "belongs": clean(r.belongs, 130),
                # to choose the domain it already has would say nothing
                "choices": [p for p in paths if p[0] != sorted_to],
            }
        )

    learned = []
    for x in await learning.learned(board.db):
        d = of.get(x.domain_id or "")
        goes = f"Goes under {clean(d.path, 130)}" if d else "Under no domain"
        goes = {"skip": "Not worth showing", "keep": "Never skip"}.get(x.verdict or "", goes)
        learned.append({"id": x.id, "goes": goes, "about": clean(x.about, 160), "sender": clean(x.sender, 120), "at": x.at})  # fmt: skip
    weeks = [
        {"name": f"{(m := date.fromisoformat(w.monday)):%b} {m.day}", "right": w.right, "marked": w.marked}
        for w in await learning.weeks(board.db, now, board.facts.tz)
    ]  # fmt: skip

    empty = EMPTY[state.show]
    if state.domain or state.before:
        empty = "Nothing here."
    total = shown.total
    return {
        **await owners_view.tabs(board, now, "trial"),
        "state": state,
        "vals": state.vals(),
        "mode_line": MODE_WORDS[sorting["mode"]],
        "no_account": sorting["wanted"] != "off" and not sorting["account"],
        "windows": WINDOWS,
        "rows": rows,
        "total": {"sorted": total.sorted, "marked": total.marked, "right": total.right, "share": percent(total)},
        "shows": SHOW_WORDS,
        "filters": [("", "All domains"), *paths, (trial.UNCLEAR, "Unclear"), (trial.SKIP, "Skipped")],
        "results": out,
        "learned": learned,
        "weeks": weeks,
        "rules": await learning.rules(board.db),
        "older": got.older,
        "empty": empty,
        "cost_today": _spell(spent.today),
        "cost_week": _spell(spent.week),
        "waiting": _many(spent.waiting, "message"),
        "waiting_n": spent.waiting,
    }  # fmt: skip
