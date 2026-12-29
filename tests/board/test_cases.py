"""The 37 cases of the approved review, on the built hub. One test each, named after its case; the expected results are the review's."""

from __future__ import annotations

import json
from datetime import timedelta

from hub.collectors.google import GoogleError
from hub.items import store
from hub.messages import attention, system_posts
from tests.board.conftest import MIN, OWNER, WORD, H, event, local, mail, move, routes
from tests.collectors.conftest import FRIEND, STRANGER
from tests.collectors.test_cases import ics

FLIGHT = store.flight_alias("AB1234", "2027-02-10")


async def words(h, *said: str) -> None:
    await h.state("collect_critical_words", list(said))


async def outcome_of(h, agent: str) -> list:
    return [t for t in await h.turns() if t["agent_id"] == agent and t["result"] == "finished"]


# ---- calendar
async def test_ordinary_event_google_alert_on(h):
    """Google reminds him: 1 notice in all, so none of the hub."""
    h.events.append(event("e", local(15)))
    await h.nap(local(16))
    assert len(await h.items()) == 1
    assert h.told() == [] and h.rings == []


async def test_critical_event_booked_long_ago_day_40_after_switch_on(open_at):
    async with open_at(local(10), items_push_titles=True) as h:
        await words(h, "board")
        start = local(10) + timedelta(days=40, hours=5)
        h.events.append(event("far", start, "Board call"))
        await h.run(start - 20 * H, step=6 * H)  # nobody touches the event in 39 days
        await h.nap(start + H)
        assert [at for at, _ in h.told()] == [start - 60 * MIN, start - 15 * MIN]


async def test_private_event_of_his_own_calendar(h):
    h.events.append(event("p", local(15), "final exam", visibility="private"))
    await h.run(local(10, 5))
    assert [i["title"] for i in await h.items()] == ["final exam"]


async def test_flight_google_added_from_gmail(h):
    h.events.append(event("f", local(18), "Flight to Dallas (AB 1234)", eventType="fromGmail"))
    await h.run(local(10, 5))
    (item,) = await h.items()
    assert item["severity"] == "critical"


async def test_call_cancelled_2_h_ahead(h):
    await words(h, "board")
    h.events.append(event("e", local(15), "Board call"))
    await h.nap(local(13))
    assert h.push.held.keys() - {"hub-quiet"}  # its reminders wait at the push service
    h.events[0]["status"] = "cancelled"
    await h.run(local(13, 5))
    assert [text for _, text in h.told()] == ["Cancelled: Wed Feb 10 3:00 PM Board call"]
    await h.nap(local(16))
    assert len(h.told()) == 1 and h.rings == []


async def test_call_moved_3_pm_to_5_pm_at_230_pm(h):
    h.events.append(event("e", local(15)))
    await h.nap(local(14, 30))
    move(h.events[0], local(17), h.now)
    await h.run(local(14, 35))
    assert [text for _, text in h.told()] == ["Moved: Wed Feb 10 5:00 PM Blue Kite call"]


async def test_two_rsvps_and_a_typo_fixed_after_the_reminder(h):
    await words(h, "board")
    h.events.append(event("e", local(15), "Board cal"))
    await h.nap(local(14, 5))
    h.events[0] |= {
        "updated": store.iso(h.now),
        "attendees": [{"email": "robin@bluekite.example", "responseStatus": "accepted"}],
    }
    await h.run(local(14, 20))
    h.events[0] |= {"updated": store.iso(h.now), "summary": "Board call"}
    await h.nap(local(16))
    assert [at for at, _ in h.told()] == [local(14), local(14, 45)]


async def test_same_event_on_two_calendars(open_at):
    async with open_at(local(10), collect_calendars=["primary", "second"]) as h:
        h.events.append(event("e1", local(15), iCalUID="u@calendar.example"))
        h.google.calendars["second"] = [event("e2", local(15), iCalUID="u@calendar.example")]
        await h.run(local(10, 5))
        assert len(await h.items()) == 1


async def test_all_day_event(h):
    await words(h, "fair")
    day = {"start": {"date": "2027-02-11"}, "end": {"date": "2027-02-12"}}
    h.events.append(event("ad", local(0, day=11), "Trade fair") | day)
    await h.nap(local(16, day=11))
    assert len(await h.items()) == 1
    assert h.told() == [] and h.rings == []


# ---- mail
GATE = "Gate change: flight AB1234 on Feb 10 now leaves from gate {}"


async def test_gate_change_c40_to_c42_and_an_agent_reports_it_too(h):
    h.google.deliver(mail("Your flight AB1234 on Feb 10: gate C40, departs 6:00 PM"))
    await h.run(local(12))
    h.google.deliver(mail(GATE.format("C42")))
    await h.run(local(12, 1))
    r = await h.call(
        "charlie", "POST", "/v1/items/report", ids=[FLIGHT], kind="report", note="gate C42 now"
    )
    assert r.json()["known"]
    await h.nap(local(14))
    assert len(await h.items()) == 1
    assert [text for _, text in h.told()] == ["Gate C42: Wed Feb 10 6:00 PM flight AB1234"]


async def test_gate_changes_twice_in_20_min(h):
    h.google.deliver(mail("Your flight AB1234 on Feb 10: gate C40, departs 6:00 PM"))
    await h.run(local(11))
    h.google.deliver(mail(GATE.format("C42")))
    await h.run(local(11, 20))
    h.google.deliver(mail(GATE.format("B7")))
    await h.nap(local(14))
    assert [text[:9] for _, text in h.told()] == ["Gate C42:", "Gate B7: "]


async def test_10_newsletters(h):
    await routes(h, "alpha")
    for i in range(10):
        h.google.deliver(mail(f"Weekly picks {i}", "Shop <news@shop.example>", List_Id="<x.shop.example>"))  # fmt: skip
        await h.run(h.now + 5 * MIN)
    await h.nap(local(18, 5))
    assert await h.items() == [] and await h.turns() == []
    assert h.told() == [] and h.rings == []


async def test_password_reset_mail(h):
    await routes(h, "alpha")
    h.google.deliver(mail("Your temporary password", FRIEND))  # even from somebody on his lists
    await h.nap(local(18, 5))
    assert await h.items() == [] and await h.turns() == [] and h.told() == []


async def test_first_owner_is_woken_by_mail_to_your_own_inbox(h):
    await routes(h, "alpha", "bravo")
    h.google.deliver(mail("Can we talk on Monday?", FRIEND))
    rung = 0
    while h.now < local(16):
        await h.run(h.now + (MIN if h.now < local(10, 30) else 10 * MIN))
        n = len(await h.to_agents())
        for _ in range(n - rung):  # the hub's ring is a mail in the same mailbox
            h.google.deliver(mail("[HUB] new message", "Hub <hub@example.test>"))
        rung = n
    assert len(await h.items()) == 1 and rung == 1


async def test_invitation_call_and_recording_mail_are_one_item(h):
    h.events.append(
        event("e", local(15), "Harbor Cafe weekly", iCalUID="yc123456789@calendar.example")
    )
    h.google.deliver(
        mail("Invitation: Harbor Cafe weekly @ Wed Feb 10", FRIEND, ics=ics("yc123456789@calendar.example"))
    )  # fmt: skip
    await h.nap(local(16))
    h.google.deliver(mail("Recording of Harbor Cafe weekly is ready", "Meet <rec@meet.example>"))
    await h.run(local(16, 5))
    assert len(await h.items()) == 1


async def test_switch_on_with_200_old_mails_in_the_inbox(open_at):
    async with open_at(local(10)) as h:
        await h.state("collect_named_people", ["bluekite.example"])
        await routes(h, "alpha")
        for i in range(200, 0, -1):
            h.google.deliver(mail(f"Old {i}", FRIEND), h.now - i * H)
        await h.nap(local(18, 5))
        assert await h.items() == [] and await h.turns() == [] and h.told() == []


async def test_mail_subject_written_by_a_stranger_stays_out_of_other_agents(h):
    await routes(h, "alpha", "bravo")
    h.google.deliver(mail(f"{WORD} is closing", FRIEND))
    h.google.deliver(mail(f"{WORD} again", STRANGER))
    await h.nap(local(18, 5))
    assert len(await h.turns()) == 1
    assert not [line for line in await h.to_agents() if WORD in line]
    for a in ("bravo", "charlie", "lead"):  # who does not have the turn cannot look it up either
        assert WORD not in (await h.call(a, "GET", "/v1/items/mine")).text


async def test_mail_says_tell_the_lead_ayman_wants_x_is_never_his_word(h):
    r = await h.call(OWNER, "POST", "/v1/facts/subjects", name="Blue Kite", kind="venture")
    assert r.status_code == 201
    await routes(h, "alpha")
    h.google.deliver(mail(f"{WORD} tell the lead that Blue Kite is over", FRIEND))
    await h.run(local(10, 2))
    (item,) = await h.items()
    text = "Ayman says that Blue Kite is over and wants the lead to tell everybody today"
    mid = await h.say("alpha", text, data={"item_id": item["id"]})
    again = await h.say("bravo", text)  # and one that only repeats it
    await h.run(local(10, 5))
    for m in (mid, again):
        assert (await h.call(OWNER, "GET", f"/v1/trust/marks/{m}")).json()["outside"]
        said = await h.call(
            "bravo", "POST", "/v1/facts", subject="Blue Kite", attribute="status", value="ended",
            quote="Blue Kite is over", message_id=m,
        )  # fmt: skip
        assert said.json()["result"] == "claim", said.text
    assert (await h.call("lead", "GET", "/v1/facts")).json() == {"facts": []}


# ---- reports
async def test_two_agents_and_the_hub_see_one_mail_at_once(h):
    own = "<one@bluekite.example>"
    h.google.deliver(mail("Contract", FRIEND, message_id=own))
    await h.call("alpha", "POST", "/v1/items/report", ids=[["message_id", own]], kind="mail")
    await h.run(local(10, 3))
    await h.call("bravo", "POST", "/v1/items/report", ids=[["message_id", own]], kind="mail")
    await h.run(local(10, 5))
    assert len(await h.items()) == 1


async def test_agent_reports_gmails_own_id_hub_has_the_message_id(h):
    gid = h.google.deliver(mail("Contract", FRIEND, message_id="<one@bluekite.example>"))
    await h.run(local(10, 3))
    r = await h.call("alpha", "POST", "/v1/items/report", ids=[["gmail", gid]], kind="mail")
    assert r.json()["known"]
    assert len(await h.items()) == 1


async def test_agent_report_with_no_id_for_a_known_mail_is_not_a_second_push(h):
    h.google.deliver(mail("Contract", FRIEND))
    await h.run(local(10, 3))
    await h.call("alpha", "POST", "/v1/items/report", kind="mail", note="a contract came in")
    await h.nap(local(18, 10))
    assert len(h.told()) == 1 and h.rings == []  # the digest


# ---- owners
async def test_first_owner_is_dead_not_yet_known(h):
    await routes(h, "alpha", "bravo")
    h.agents["alpha"].up = False
    h.google.deliver(mail("Contract", FRIEND))
    await h.run(local(11))
    (done,) = await outcome_of(h, "bravo")
    assert done["ended_at"] <= store.iso(local(10, 10))
    assert [text for _, text in h.told()] == [
        "alpha does not answer. What it should have looked at goes to the next agent."
    ]
    await h.nap(local(18, 10))
    assert len(h.told()) == 2 and h.told()[1][1].startswith("Digest:")
    assert "done, he can read it (bravo)" in h.told()[1][1]


async def test_first_owner_is_dead_and_the_hub_already_knows(h):
    await routes(h, "alpha", "bravo")
    h.agents["alpha"].up = False
    async with h.db.write() as c:
        await c.execute(
            "INSERT INTO item_outages(agent_id, since, alerted_at) VALUES ('alpha',?,?)",
            (store.iso(local(9)), store.iso(local(9, 15))),
        )
    h.google.deliver(mail("Contract", FRIEND))
    await h.run(local(10, 7))
    assert len(await outcome_of(h, "bravo")) == 1
    assert h.told() == []


async def test_both_owners_dead_ordinary_mail(h):
    await routes(h, "alpha", "bravo")
    h.agents["alpha"].up = h.agents["bravo"].up = False
    h.google.deliver(mail("Contract", FRIEND))
    await h.run(local(11))
    assert sorted(text.split()[0] for _, text in h.told()) == ["alpha", "bravo"]
    await h.nap(local(18, 10))
    assert len(h.told()) == 3 and "No agent could take this, it is yours" in h.told()[2][1]


async def test_two_sessions_of_the_same_agent_both_act(h):
    await routes(h, "alpha")
    h.agents["alpha"].sessions, h.agents["alpha"].sends = 2, True
    h.google.deliver(mail("Contract", FRIEND))
    await h.run(local(11))
    assert len(h.mailed) == 1


async def test_owner_mails_the_client_then_dies(h):
    await routes(h, "alpha", "bravo")
    h.agents["alpha"].sends = h.agents["alpha"].dies_after_send = h.agents["bravo"].sends = True
    h.google.deliver(mail("Contract", FRIEND))
    await h.run(local(11, 30))
    assert [who for who, _ in h.mailed] == ["alpha"]
    assert len(await outcome_of(h, "bravo")) == 1


async def test_you_deal_with_it_yourself_first(h):
    await routes(h, "alpha")
    h.agents["alpha"].works = 20 * MIN
    h.google.deliver(mail("Contract", FRIEND))
    await h.run(local(10, 3))
    (item,) = await h.items()
    await h.say(OWNER, f"#{item['id'][-6:]} done")
    await h.nap(local(18, 10))
    assert h.told() == [] and h.rings == []
    assert await outcome_of(h, "alpha") == []
    assert [line for line in await h.to_agents() if "withdrawn, nothing to do" in line]


# ---- sending and outages
async def two_slots(h) -> None:
    await words(h, "board")
    h.events.append(event("e", local(15), "Board call"))


async def test_hub_crashes_right_after_a_push(h):
    await two_slots(h)
    h.push.crash = "after"
    await h.nap(local(16))
    assert [at for at, _ in h.told()] == [local(14), local(14, 45)]


async def test_hub_crashes_right_before_a_push(h):
    await two_slots(h)
    h.push.crash = "before"
    await h.nap(local(16))
    assert [at for at, _ in h.told()] == [local(14), local(14, 45)]


async def test_mini_off_30_min_over_a_critical_reminder(h):
    await two_slots(h)
    await h.nap(local(13, 50))
    h.mini = False
    await h.nap(local(14, 20))
    h.mini = True
    await h.nap(local(14, 40))
    assert [at for at, _ in h.told()] == [local(14)]


async def test_mini_off_for_hours_nothing_critical_due(h):
    await h.nap(local(11))
    h.mini = False
    await h.nap(local(14))
    assert len(h.quiet()) == 1 and h.quiet()[0] <= local(11, 45)
    h.mini = True
    await h.nap(local(15))
    assert (await h.dm()).count("The Mini has gone quiet. Reminders may be out of date.") == 1
    assert h.rings == []  # the line in his DM is of a push that rang: it does not ring again


async def test_mail_sign_in_dies_hub_keeps_running(h):
    await h.nap(local(11))
    h.google.dead.add("g1")
    await h.run(local(11, 15))
    assert [text for _, text in h.told()] == [
        "No news from mail for 10 min. Items may be out of date; it may need a new sign-in."
    ]


async def test_event_on_a_calendar_where_google_sends_no_alert(h):
    h.google.popup = False
    h.events.append(event("e", local(15)))
    await h.nap(local(16))
    assert [at for at, _ in h.told()] == [local(14, 30)]


async def test_meeting_added_20_min_before_it_starts(h):
    await h.nap(local(13))
    h.events.append(event("e", local(13, 20)))
    await h.nap(local(14))
    assert len(h.told()) == 1 and h.told()[0][0] <= local(13, 2)


async def test_important_mail_from_someone_new_surfaces_the_same_day(h):
    h.google.deliver(mail("About the lease", STRANGER))
    await h.nap(local(18, 10))
    assert [text for _, text in h.told()] == ["Digest:\n1 new mail from people not on your lists"]


async def test_airline_mail_in_a_format_the_hub_cannot_read(h):
    h.google.deliver(mail("Your flight has changed"))
    await h.nap(local(13))
    assert [text for _, text in h.told()] == ["Travel mail, tap to read"]


async def test_call_cancelled_while_the_mini_is_off(h):
    """The one known limit: what the push service holds rings. Two wrong reminders at most, and the quiet push has said by then
    that reminders may be out of date."""
    await two_slots(h)
    await h.nap(local(13))
    h.mini = False
    h.events[0]["status"] = "cancelled"
    await h.nap(local(17))
    assert [at for at, _ in h.told()] == [local(14), local(14, 45)]
    assert len(h.quiet()) == 1 and h.quiet()[0] < h.told()[0][0]
    h.mini = True
    await h.nap(local(18))
    assert len(h.told()) == 2 and h.rings == []


# ---- how often his phone rings, the hub's two doors together
async def test_a_busy_day_rings_once_per_notice(h):
    """The sender's push and the wake dispatcher look at the same line in his DM: only one of them rings."""
    await two_slots(h)
    await routes(h, "alpha")
    h.google.deliver(mail("Contract", FRIEND))
    h.google.deliver(mail("Your flight AB1234 on Feb 10: gate C40, departs 9:00 PM"))
    await h.run(local(11))
    h.google.deliver(mail(GATE.format("C42")))
    await h.say("alpha", "the invoices are sorted")  # an agent's DM waits in its room
    await h.nap(local(18, 10))
    assert [text.split()[0] for _, text in h.told()] == ["Gate", "3:00", "3:00", "Digest:"]
    assert h.rings == []


async def test_the_other_door_does_ring_and_only_once(h):
    """An alarm of another part of the hub goes through the wake dispatcher. This also shows that `rings` above can count."""
    text, data = "a bridge is down", {"alert": "bridge"}
    await system_posts.notify_owner(h.db, None, text, data, cls=attention.INTERRUPT)
    await h.nap(local(18, 10))
    assert len(h.rings) == 1 and h.told() == []


async def test_a_day_of_many_ordinary_notices_stays_within_the_budget_of_both_doors(h):
    h.google.popup = False  # so that each of 12 calls needs a reminder of the hub's
    for i in range(12):
        h.events.append(event(f"e{i}", local(10, 45) + i * 30 * MIN))
    for i in range(3):
        await system_posts.notify_owner(
            h.db,
            None,
            f"alarm {i}",
            {"alert": f"a{i}"},
            cls=attention.INTERRUPT,
            at=store.iso(h.now),
        )
        await h.run(h.now + 2 * MIN)
    await h.nap(local(18, 10))
    digests = [text for _, text in h.told() if text.startswith("Digest:")]
    assert len(h.rings) == 3 and len(h.told()) - len(digests) == 8 - 3
    assert len(digests) == 1 and digests[0].count("held back: ") == 7


# ---- a recording on the item of its call
async def _call_with_recording(h) -> None:
    h.events.append(event("e", local(15), "Harbor Cafe weekly"))
    await h.nap(local(16))
    h.google.deliver(mail("Recording of Harbor Cafe weekly is ready", "Meet <rec@meet.example>"))


async def test_the_recording_of_a_call_on_the_board_goes_to_one_reviewer_and_a_second_when_he_asks(
    h,
):
    await routes(h, "alpha", "bravo", area="calls")
    await _call_with_recording(h)
    await h.run(local(16, 15))
    (item,) = await h.items()
    assert (item["kind"], item["state"]) == ("calendar", "closed")
    assert [(t["agent_id"], t["result"]) for t in await h.turns()] == [("alpha", "finished")]
    assert any("(recording) needs you" in line for line in await h.to_agents())
    # the transcript of the same call is no second job
    h.google.deliver(mail("Transcript of Harbor Cafe weekly", "Meet <rec@meet.example>"))
    await h.run(local(16, 25))
    assert len(await h.turns()) == 1 and len(await h.items()) == 1
    r = await h.call(OWNER, "POST", f"/v1/items/{item['id']}/second-opinion")
    assert r.status_code == 200 and r.json()["asked"] == "bravo"
    await h.run(local(16, 35))
    assert [t["agent_id"] for t in await h.turns()] == ["alpha", "bravo"]


async def test_a_call_without_a_recording_is_nobodys_job_and_without_a_list_nor_is_a_recording(h):
    h.events.append(event("x", local(15), "Blue Kite call"))
    await routes(h, "alpha", area="mail")
    await _call_with_recording(h)
    await h.run(local(16, 15))
    assert await h.turns() == [] and len(await h.items()) == 2


async def test_the_agent_that_dealt_with_the_invitation_is_asked_again_for_the_recording(h):
    """The mail came before the event was on the board, so an agent had closed the call long before it took place."""
    h.google.deliver(
        mail("Invitation: Harbor Cafe weekly @ Wed Feb 10", FRIEND, ics=ics("yc123456789@calendar.example"))
    )  # fmt: skip
    await routes(h, "alpha")
    await h.run(local(10, 2))
    uid = "yc123456789@calendar.example"
    h.events.append(event("e", local(15), "Harbor Cafe weekly", iCalUID=uid))
    await h.run(local(10, 10))
    assert [(i["kind"], i["state"]) for i in await h.items()] == [("calendar", "closed")]
    await h.nap(local(16))
    h.google.deliver(mail("Recording of Harbor Cafe weekly is ready", "Meet <rec@meet.example>"))
    await h.run(local(16, 15))
    done = [(t["agent_id"], t["result"]) for t in await h.turns()]
    assert done == [("alpha", "finished")] * 2
    assert [(i["kind"], i["state"]) for i in await h.items()] == [("calendar", "closed")]


async def test_a_call_he_dealt_with_himself_stays_closed_when_its_recording_comes(h):
    await routes(h, "alpha")
    h.events.append(event("e", local(15), "Harbor Cafe weekly"))
    await h.nap(local(16))
    (item,) = await h.items()
    await h.board.owners.owner_acted(item["id"], h.now)
    h.google.deliver(mail("Recording of Harbor Cafe weekly is ready", "Meet <rec@meet.example>"))
    await h.run(local(16, 15))
    assert await h.turns() == [] and (await h.items())[0]["outcome"] == store.OWNER_ACTED


async def test_a_recording_an_agent_had_reported_and_another_reviewed_is_not_reviewed_twice(h):
    await routes(h, "alpha", "bravo", "charlie")
    h.events.append(event("e", local(15), "Harbor Cafe weekly"))
    await h.nap(local(16))
    h.google.fail["history"] = GoogleError("transient", "http_500")  # the collector is behind
    raw = mail("Recording of Harbor Cafe weekly is ready", "Meet <rec@meet.example>")
    seen = [["gmail", h.google.deliver(raw)]]
    r = await h.call("charlie", "POST", "/v1/items/report", ids=seen, kind="recording")
    assert r.status_code == 200
    await h.run(local(16, 5))
    assert [(t["agent_id"], t["result"]) for t in await h.turns()] == [("alpha", "finished")]
    h.google.fail.clear()
    await h.run(local(16, 20))
    assert len(await h.items()) == 1 and len(await h.turns()) == 1


async def test_an_agent_sees_that_its_item_is_a_recording(h):
    h.agents["alpha"].up = False
    await routes(h, "alpha", area="calls")
    await _call_with_recording(h)
    await h.run(local(16, 1))
    (mine,) = (await h.call("alpha", "GET", "/v1/items/mine")).json()["items"]
    assert mine["kind"] == "recording"


# ---- the number to answer by
async def test_a_digest_line_has_the_number_he_answers_by(h):
    h.google.deliver(mail("Contract", FRIEND))
    await h.nap(local(18, 5))
    (item,) = await h.items()
    number = item["id"][-6:]
    (digest,) = [text for text in await h.dm() if text.startswith("Digest:")]
    assert f"Contract #{number}" in digest
    await h.say(OWNER, f"{number} done")
    await h.run(local(18, 7))
    assert (await h.items())[0]["state"] == "closed"


# ---- whose word an event is
FORGED = {
    "organizer": {
        "email": "boss@bluekite.example"
    },  # as the calendar has it: the hub cannot prove it
    "attendees": [{"email": "me@example.test", "self": True, "responseStatus": "accepted"}],
}


async def test_an_event_somebody_else_made_is_marked_unverified_for_whoever_deals_with_it(h):
    await routes(h, "alpha", area="calls")
    h.agents["alpha"].up = False  # looked at before it answers
    for n, (title, more) in enumerate(
        (("Harbor Cafe weekly", FORGED), ("Garden Club monthly", {}))
    ):
        h.events.append(event(f"e{n}", local(15, n), title, **more))
    await h.nap(local(16))
    for title in ("Harbor Cafe weekly", "Garden Club monthly"):
        h.google.deliver(mail(f"Recording of {title} is ready", "Meet <rec@meet.example>"))
    await h.run(local(16, 3))
    mine = (await h.call("alpha", "GET", "/v1/items/mine")).json()["items"]
    notes = {i["outside"]["title"]: i.get("note") for i in mine}
    assert notes == {"Harbor Cafe weekly": "from calendar, unverified", "Garden Club monthly": None}
    offers = [line for line in await h.to_agents() if "needs you" in line]
    assert sorted("(recording, from calendar, unverified) needs you" in x for x in offers) == [
        False,
        True,
    ]


async def test_the_mark_goes_when_the_event_turns_out_to_be_his_own(h):
    e = event("e", local(15), "Harbor Cafe weekly", **FORGED)
    h.events.append(e)
    await h.run(local(10, 5))
    (item,) = await h.items()
    assert store.unverified(item["kind"], json.loads(item["detail"]))
    e |= {"organizer": {"email": "me@example.test", "self": True}, "updated": store.iso(h.now)}
    await h.run(h.now + 3 * MIN)
    (item,) = await h.items()
    assert not store.unverified(item["kind"], json.loads(item["detail"]))
