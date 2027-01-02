"""AI news on Home (item 38): Ayman's own session only. A short list beside the projects; the drawer has the lines and the links."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse

from hub.auth.deps import AuthContext
from hub.console import timefmt
from hub.console.compress import Compressed
from hub.console.home_next_router import _him, _on, _reader
from hub.console.text import clean
from hub.dashboard.router import render
from hub.news import items as news_items
from hub.news.feeds import FEEDS
from hub.news.service import News
from hub.rooms.errors import HubError

ID, DAY = 64, 10
SECTIONS = {
    "new": ("Advancements", "Releases and discoveries, as their makers describe them"),
    "talk": ("Hype", "The extreme, possibly dystopian side: what is claimed, not what is proven"),
    "quiet": (
        "Quiet signal",
        "Behind the noise: what hardly anybody noticed. Each line says how sure it is",
    ),
}
CLAIMS = {
    "confirmed": "said by who did it, or an official record",
    "reported": "told by somebody else",
    "speculation": "a forecast, an opinion or a plan",
}
NOTHING = "Nothing worth it today"
router = APIRouter(
    prefix="/dashboard/home-next/news",
    tags=["console"],
    include_in_schema=False,
    route_class=Compressed,
    dependencies=[Depends(_on)],
)


def _name(day: str, today: str) -> str:
    try:
        d = date.fromisoformat(day)
    except ValueError:
        return day
    return "Today" if day == today else f"{timefmt.WEEKDAYS[d.weekday()]}, {timefmt.md12(day)}"


async def side(request: Request) -> dict[str, Any] | None:
    """What Home's side column shows: the newest day. None: nothing chosen yet, or switched off."""
    news: News = request.app.state.news
    if not await news.on() or not (days := await news.days(1)):
        return None
    rows = await news.first(days[0])
    none = {"id": "none", "line": NOTHING, "label": "AI news"}
    return {
        "day": _name(days[0], _today(news)),
        "rows": [none]
        if not rows
        else [
            {
                "id": x.id,
                "line": clean(x.line, 220),
                # a quiet signal never stands anywhere without how sure it is
                "label": " · ".join(
                    y for y in (SECTIONS[x.section][0], clean(x.source, 60), x.claim) if y
                ),
            }
            for x in rows
        ],
    }


def _today(news: News) -> str:
    from zoneinfo import ZoneInfo

    return datetime.now(UTC).astimezone(ZoneInfo(news.tz)).date().isoformat()


async def _panel(request: Request, day: str = "", **more: Any) -> HTMLResponse:
    news: News = request.app.state.news
    today, days = _today(news), await news.days()
    day = day if day in days else (days[0] if days else "")
    rows = await news.shown(day) if day else []
    tasks = await news_items.tasks(news.db, [x.id for x in rows])
    # a feed of today that is still to be asked again is left out; one that found nothing says so
    made = dict.fromkeys(SECTIONS, bool(day))
    if day == today:
        made = dict(zip(FEEDS, await news.chosen(day), strict=True))
    groups = [
        {
            "key": key, "name": name, "hint": hint,
            "rows": [
                {"id": x.id, "line": clean(x.line, 220), "why": clean(x.why, 160), "title": clean(x.title, 200),
                 "source": clean(x.source, 60), "link": x.link, "at": x.at, "mark": x.mark,
                 "claim": x.claim, "claim_hint": CLAIMS.get(x.claim or "", ""), "how": x.how, "task": tasks.get(x.id)}
                for x in rows if x.section == key
            ],
        }
        for key, (name, hint) in SECTIONS.items()
    ]  # fmt: skip
    return render(
        request,
        "console/home/_news.html",
        day=day,
        days=[{"key": d, "name": _name(d, today)} for d in days],
        groups=[g for g in groups if g["rows"] or made[g["key"]]],
        nothing=NOTHING,
        on=await news.on(),
        **more,
    )


@router.get("", response_class=HTMLResponse)
async def panel(
    request: Request, day: str = "", ctx: AuthContext = Depends(_reader)
) -> HTMLResponse:
    return await _panel(request, day[:DAY])


@router.post("/mark", response_class=HTMLResponse)
async def mark(
    request: Request,
    item: str = Form(alias="id", max_length=ID),
    to: Literal["more", "less", "clear"] = Form(),
    day: str = Form(default="", max_length=DAY),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    news: News = request.app.state.news
    try:
        await news.mark(ctx, item, None if to == "clear" else to, datetime.now(UTC))
    except HubError:
        return await _panel(request, day, error="Nothing changed: it is no longer there.")
    return await _panel(request, day)


@router.post("/switch", response_class=HTMLResponse)
async def switch(
    request: Request,
    to: Literal["on", "off"] = Form(),
    ctx: AuthContext = Depends(_him),
) -> HTMLResponse:
    news: News = request.app.state.news
    await news.switch(ctx, to == "on", datetime.now(UTC))
    said = "News is on. The next choice comes in the morning." if to == "on" else "News is off. Nothing is read any more."  # fmt: skip
    return await _panel(request, said=said)
