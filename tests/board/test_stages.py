"""The 20 cases of the approved review that were judged from reading (stages 1, 2b and 3), on the built hub."""

from __future__ import annotations

from datetime import timedelta
from zoneinfo import ZoneInfo

from hub.collectors.google import GoogleError
from hub.facts import attach
from hub.items.store import iso
from tests.board.conftest import MIN, OWNER, H, event, local, mail, routes
from tests.collectors.conftest import FRIEND, STRANGER

DAY = timedelta(days=1)


async def subject(h, name: str = "Blue Kite", kind: str = "venture", *aliases: str) -> None:
    r = await h.call(
        OWNER, "POST", "/v1/facts/subjects", name=name, kind=kind, aliases=list(aliases)
    )
    assert r.status_code == 201, r.text


async def passes_on(h, mid: str, quote: str, **body) -> dict:
    """An agent saves what he told it, with the message that proves it."""
    r = await h.call("bravo", "POST", "/v1/facts", quote=quote, message_id=mid, **body)
    assert r.status_code == 200, r.text
    return r.json()


async def facts(h) -> dict[tuple[str, str], dict]:
    got = (await h.call("charlie", "GET", "/v1/facts")).json()["facts"]
    return {(f["subject"], f["attribute"]): f for f in got}


async def value(h, name: str = "Blue Kite", attribute: str = "status") -> str | None:
    f = (await facts(h)).get((name, attribute))
    return f["value"] if f else None


async def card(h, session: str = "s") -> str:
    text = await attach.for_session(h.db, session, "on", h.now)
    assert text is not None
    return text


async def open_questions(h) -> list:
    return await h.db.fetchall("SELECT * FROM fact_questions WHERE closed_at IS NULL ORDER BY id")


# ---- facts
async def test_what_if_we_restarted_x_is_ignored(h):
    await subject(h)
    await h.say(OWNER, "Blue Kite is over")
    await h.run(h.now + MIN)
    assert await value(h) == "ended"
    mid = await h.say(OWNER, "What if we restarted Blue Kite?")
    out = await passes_on(
        h, mid, "What if we restarted Blue Kite?", subject="Blue Kite", attribute="status", value="live"
    )  # fmt: skip
    await h.run(h.now + MIN)
    assert out["result"] == "refused"
    assert await value(h) == "ended" and not await open_questions(h)


async def test_a_name_that_matches_nothing_is_one_question(h):
    for _ in range(2):
        mid = await h.say(OWNER, "Harbor Cafe is live")
        out = await passes_on(
            h, mid, "Harbor Cafe is live", subject="Harbor Cafe", attribute="status", value="live"
        )
        assert out["result"] == "asked"
        await h.run(h.now + MIN)
    (q,) = await open_questions(h)
    await h.nap(local(18, 5))
    assert f'Question {q["id"][-6:]}: Who or what is "Harbor Cafe"?' in h.told()[0][1]
    await h.say(OWNER, f"{q['id'][-6:]} new:venture")
    await h.run(h.now + MIN)
    assert await value(h, "Harbor Cafe") == "live"


async def test_two_names_one_letter_apart_asked_once_and_remembered(h):
    await subject(h, "Blue Kite")
    await subject(h, "Blue Kita")

    async def said(what: str) -> str:
        quote = f"Blue Kito is {what}"
        mid = await h.say(OWNER, quote)
        out = await passes_on(h, mid, quote, subject="Blue Kito", attribute="status", value=what)
        await h.run(h.now + MIN)
        return out["result"]

    assert await said("live") == "asked"
    assert await value(h) is None and await value(h, "Blue Kita") is None
    await h.nap(local(18, 5))
    (q,) = await open_questions(h)
    assert "Blue Kite" in h.told()[0][1] and "Blue Kita" in h.told()[0][1]
    await h.say(OWNER, f"{q['id'][-6:]} Blue Kite")
    await h.run(h.now + MIN)
    assert await value(h) == "live"
    assert await said("paused") in ("saved", "confirmed")
    assert await value(h) == "paused" and not await open_questions(h)


async def test_an_old_chat_imported_late_is_history_by_the_date_he_said_it(h):
    await subject(h)
    old = await h.say(OWNER, "Blue Kite is live")
    async with h.db.write() as c:
        await c.execute(
            "UPDATE messages SET created_at=? WHERE id=?", (iso(local(9, month=1)), old)
        )
    await h.say(OWNER, "Blue Kite is over")
    await h.run(h.now + MIN)
    out = await passes_on(
        h, old, "Blue Kite is live", subject="Blue Kite", attribute="status", value="live"
    )
    assert out["result"] == "history"
    assert await value(h) == "ended"
    past = (await h.call("charlie", "GET", "/v1/facts/subject/Blue Kite?history=true")).json()
    assert "PAST status: live (said 2027-01-10" in past["text"]


async def test_a_job_that_starts_next_month_is_scheduled(h):
    quote = "I start as a baker at Harbor Cafe on March 1"
    mid = await h.say(OWNER, quote)
    start = local(0, day=1, month=3)
    out = await passes_on(
        h, mid, quote, subject="Ayman", attribute="job", value="baker at Harbor Cafe", category="job",
        valid_from=start.isoformat(),
    )  # fmt: skip
    assert out["result"] == "scheduled", out
    assert (await facts(h)) == {}
    await h.run(start + H, step=6 * H)
    await h.run(h.now + MIN)  # a read shows it after the next sweep
    assert await value(h, "Ayman", "job") == "baker at Harbor Cafe"


async def test_a_venture_paused_stands_with_its_date(h):
    await subject(h)
    await h.say(OWNER, "Blue Kite is on hold")
    await h.run(h.now + MIN)
    assert "PAUSED: Blue Kite (since 10 Feb 2027)" in await card(h)


async def test_he_moves_city_and_what_hangs_on_the_old_one_is_checked(h):
    async def his(quote: str, **body) -> None:
        r = await h.call(OWNER, "POST", "/v1/facts", subject="Ayman", quote=quote, **body)
        assert r.json()["result"] == "saved", r.text

    await his("I live in Dallas", attribute="home", value="Dallas", category="home")
    await his("", attribute="job", value="baker in Dallas", category="job")
    await his("", attribute="gym", value="only gyms in north Dallas", category="preference")
    await his("", attribute="coffee", value="no sugar", category="preference")
    await h.run(h.now + H, step=5 * MIN)
    await h.say(OWNER, "I moved to Austin")
    await his("I moved to Austin", attribute="home", value="Austin", category="home")
    due = {f["attribute"] for f in (await facts(h)).values() if f["unconfirmed_since"]}
    assert due == {"job", "gym"}
    await h.nap(local(8, 10, day=11))
    asked = h.told()[-1][1]
    assert "Is your job still baker in Dallas?" in asked and "Is your gym still" in asked
    assert "coffee still" not in asked


async def test_he_ignores_questions(h):
    """At most 3 a digest; the fact is shown as unconfirmed; not put again for 14 days."""
    for i in range(5):
        await h.call(
            OWNER, "POST", "/v1/facts", subject="Ayman", attribute=f"habit_{i}", value=f"habit {i}",
            category="other",
        )  # fmt: skip
    await h.run(h.now + 91 * DAY, step=DAY / 2)
    start = h.now
    shown: list[tuple] = []
    while h.now < start + 16 * DAY:
        await h.nap(h.now + 5 * MIN)
        await h.run(h.now + H, step=H)
    for at, text in h.told():
        asked = [line for line in text.splitlines() if line.startswith("Question ")]
        assert len(asked) <= 3
        shown += [(at, line.split(": ", 1)[1]) for line in asked]
    assert len({q for _, q in shown}) == 5
    for q in {q for _, q in shown}:
        times = [at for at, line in shown if line == q]
        assert all(b - a >= 14 * DAY for a, b in zip(times, times[1:], strict=False))
    assert len(shown) > 5  # and it does come back after that
    assert all(f["unconfirmed_since"] for f in (await facts(h)).values())


async def test_drive_unreachable_the_card_still_comes_with_its_date(h):
    """The card is made of the hub's own rows. With Google gone as well it is the same, and says of which day it is."""
    await subject(h)
    await h.say(OWNER, "Blue Kite is live")
    await h.run(h.now + MIN)
    down = GoogleError("transient", "http_500")
    h.google.fail = dict.fromkeys(("events", "history", "profile", "event"), down)
    await h.nap(h.now + H)
    text = await card(h)
    assert text.startswith("NOW 10 Feb 2027.") and "LIVE: Blue Kite" in text


async def test_search_home_base_style_nickname_finds_the_venture(h):
    await subject(h, "HarborBase", "venture", "HB")
    for name in ("harbor base", "Harbor-Base", "hb"):
        r = await h.call("charlie", "GET", f"/v1/facts/subject/{name}")
        assert r.status_code == 200 and r.json()["name"] == "HarborBase"
    near = await h.call("charlie", "GET", "/v1/facts/subject/harbour base")
    assert near.status_code == 404 and "HarborBase" in near.text


async def test_an_agent_reads_facts_and_gets_only_the_current_one(h):
    await subject(h)
    for what in ("Blue Kite is live", "Blue Kite is on hold", "Blue Kite is over"):
        await h.say(OWNER, what)
        await h.run(h.now + MIN)
    got = (await h.call("charlie", "GET", "/v1/facts")).json()["facts"]
    assert [(f["subject"], f["value"]) for f in got] == [("Blue Kite", "ended")]
    text = (await h.call("charlie", "GET", "/v1/facts/subject/Blue Kite")).json()["text"]
    assert "ended" in text and "live" not in text and "paused" not in text


async def test_a_strangers_mail_says_the_plan_renews_is_a_claim_only(h):
    await subject(h)
    h.google.deliver(mail("Your Blue Kite plan renews tomorrow for 900", STRANGER))
    r = await h.call(
        "alpha", "POST", "/v1/facts", subject="Blue Kite", attribute="plan", value="renews for 900",
        category="money", quote="Your plan renews tomorrow for 900", origin="outside",
    )  # fmt: skip
    assert r.json()["result"] == "claim"
    await h.nap(local(18, 5))
    assert await facts(h) == {} and not await open_questions(h)
    assert "900" not in str(h.told())


# ---- the board
async def test_his_password_changes_one_alarm_to_sign_in_again(h):
    await h.nap(local(11))
    h.google.dead |= {"g1"}
    await h.nap(local(16))
    assert [text for _, text in h.told()] == [
        "No news from mail for 10 min. Items may be out of date; it may need a new sign-in."
    ]
    h.google.token["gmail"] = "g2"  # he signed in again
    await h.nap(local(17))
    row = await h.db.fetchone("SELECT alarm, last_ok FROM collectors WHERE name='mail'")
    assert row is not None and row["alarm"] == 0 and row["last_ok"] >= iso(local(16, 50))
    assert len(h.told()) == 1


async def test_the_clocks_change_and_a_call_in_another_zone(open_at):
    async with open_at(local(20, day=13, month=3), items_push_titles=True) as h:
        await h.state("collect_critical_words", ["board"])
        await h.state("collect_named_people", ["bluekite.example"])
        await h.run(h.now + MIN)
        there = local(9, day=14, month=3).astimezone(ZoneInfo("Europe/Berlin"))
        e = event("e", local(9, day=14, month=3), "Board call")
        e["start"] = {"dateTime": there.isoformat(), "timeZone": "Europe/Berlin"}
        h.events.append(e)
        h.google.deliver(mail("Contract", FRIEND))
        await h.nap(local(19, day=14, month=3))
        told = h.told()
        # 8:00 is 8:00 on the new clock, the reminders are 60 and 15 min before the real start
        assert [at for at, _ in told] == [
            local(8, day=14, month=3), local(8, day=14, month=3), local(8, 45, day=14, month=3),
        ]  # fmt: skip
        assert sum("9:00 AM Board call" in text for _, text in told) == 2
        nights = await h.db.fetchone("SELECT value FROM hub_state WHERE key='board_nightly'")
        assert nights is not None and nights["value"] == iso(local(3, 30, day=14, month=3))


async def test_one_date_of_a_weekly_call_moves(h):
    await h.state("collect_critical_words", ["board"])
    for n, d in enumerate((10, 17)):
        h.events.append(
            event(
                f"w_{n}", local(15, day=d), "Board call", iCalUID="w@calendar.example",
                recurringEventId="w", originalStartTime={"dateTime": local(15, day=d).isoformat()},
            )
        )  # fmt: skip
    await h.nap(local(11))
    h.events[0] |= {
        "start": {"dateTime": local(17).isoformat()}, "end": {"dateTime": local(17, 30).isoformat()},
        "updated": iso(h.now),
    }  # fmt: skip
    await h.nap(local(18))
    await h.run(local(12, day=17), step=2 * H)
    await h.nap(local(18, day=17))
    assert [(at, text.split(":")[0]) for at, text in h.told()] == [
        (local(11), "Moved"), (local(16), "5"), (local(16, 45), "5"),
        (local(14, day=17), "3"), (local(14, 45, day=17), "3"),
    ]  # fmt: skip
    assert len(await h.items()) == 2


async def test_stop_alerts_with_reminders_queued_none_arrive(h):
    await h.state("collect_critical_words", ["board"])
    h.events.append(event("e", local(15), "Board call"))
    await h.nap(local(11))
    assert len(h.push.held) == 3  # two reminders and the quiet push
    await h.say(OWNER, "stop alerts")
    await h.nap(local(16))
    assert h.told() == [] and h.rings == []
    assert (await h.dm())[-1] == "Stopped. Only critical news still comes."


async def test_ignored_critical_push_one_repeat_then_the_digest(h):
    h.answers = False
    h.google.deliver(mail("Your flight AB1234 on Feb 10: gate C40, departs 9:00 PM"))
    await h.run(local(11))
    h.google.deliver(mail("Gate change: flight AB1234 on Feb 10 now leaves from gate C42"))
    await h.nap(local(18, 10))
    told = h.told()
    assert [at.astimezone(ZoneInfo("America/Chicago")).hour for at, _ in told] == [11, 11, 18]
    assert told[0][1] == told[1][1] and timedelta(minutes=10) <= told[1][0] - told[0][0] <= 15 * MIN
    assert told[2][1].startswith("Digest:") and "Gate C42" in told[2][1]


async def test_an_owner_that_cannot_is_skipped_before_it_is_asked(h):
    await h.call(
        OWNER, "PUT", "/v1/items/routes/*",
        routes=[{"agent_id": "alpha", "can": ["calendar"]}, {"agent_id": "bravo", "can": ["mail"]}],
    )  # fmt: skip
    h.google.deliver(mail("Contract", FRIEND))
    await h.run(local(10, 10))
    assert [(t["agent_id"], t["result"]) for t in await h.turns()] == [
        ("alpha", "skipped_cannot"), ("bravo", "finished"),
    ]  # fmt: skip
    assert len(await h.to_agents()) == 1


async def test_he_answers_in_chat_with_the_number_closed(h):
    await routes(h, "alpha")
    h.google.deliver(mail("Contract", FRIEND))
    await h.nap(local(18, 5))
    number = next(w for w in h.told()[0][1].split() if w.startswith("#"))
    await h.say(OWNER, f"{number} done")
    await h.run(h.now + MIN)
    (item,) = await h.items()
    assert (item["state"], item["outcome"]) == ("closed", "owner_acted")
    assert (await h.dm())[-1] == f"{number} is closed."
    assert h.rings == []


async def test_a_late_second_opinion_is_kept_not_sent(h):
    await routes(h, "alpha", "bravo")
    h.google.deliver(mail("Recording of Harbor Cafe weekly is ready", "Meet <rec@meet.example>"))
    await h.run(local(10, 10))
    (item,) = await h.items()
    assert item["state"] == "closed" and item["outcome"].startswith("done")
    h.agents["bravo"].works = H
    r = await h.call(OWNER, "POST", f"/v1/items/{item['id']}/second-opinion")
    assert r.json()["asked"] == "bravo"
    await h.run(local(10, 50))
    ((_, turn), (token, _)) = next(iter(h.agents["bravo"].held.items()))
    late = await h.call(
        "bravo", "POST", f"/v1/items/{item['id']}/finish", turn=turn, token=token, outcome="price is too low",
    )  # fmt: skip
    assert late.status_code == 200 and late.json()["closed"] is False
    await h.nap(local(18, 10))
    assert "price is too low" not in str(h.told()) and "too low" not in str(await h.dm())
    kept = await h.db.fetchall("SELECT what FROM item_changes WHERE what LIKE '%price is too low%'")
    assert len(kept) == 1
