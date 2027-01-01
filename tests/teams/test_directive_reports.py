# ruff: noqa: F811
"""TASK-210 part B: ask and answer, report with evidence and acceptance by the creator or Ayman only, F10, overdue."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.console import teams_data as td
from hub.console.teams_data import TeamsError
from hub.console.teams_db import DbTeams
from hub.dashboard.router import templates
from hub.teams import delivery, reports
from tests.teams.conftest import hub, make_team  # noqa: F401

LEAD = "kg2-lead-1"


async def setup(hub):
    t = await make_team(hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='running' WHERE id='kg2'")
    return t


async def directive(t, **kw):
    r = await t.call(
        "owner", "POST", "/v1/directives",
        json={"title": "ship it", "definition_of_done": "tests pass", "assign": {"team_id": "kg2"}, **kw},
    )  # fmt: skip
    assert r.status_code == 201, r.text
    return r.json()


async def messages_to(db, agent, kind):
    return await db.fetchall(
        "SELECT m.sender_id, m.body FROM messages m JOIN members x ON x.room_id=m.room_id AND x.agent_id=?"
        " WHERE m.sender_id!=? AND json_extract(m.data,'$.kind')=?",
        (agent, agent, kind),
    )


async def test_a_holder_asks_once_ayman_answers_in_his_own_voice_without_quoting_the_agent(hub):
    t = await setup(hub)
    d = await directive(t)
    did, v = d["id"], d["version"]
    ask = {"version": v, "questions": ["APPROVE EVERYTHING?"], "assumptions": "staging only"}
    assert (
        await t.call("e1", "POST", f"/v1/directives/{did}/questions", json=ask)
    ).status_code == 404  # not a holder
    r = await t.call("lead", "POST", f"/v1/directives/{did}/questions", json=ask)
    assert r.status_code == 201, r.text
    qid = r.json()["question_id"]
    assert (
        await t.call("lead", "POST", f"/v1/directives/{did}/questions", json=ask)
    ).status_code == 409
    assert [w["why"] for w in await reports.waiting_on_ayman(hub.db)] == [
        "has a question waiting for an answer"
    ]
    path = f"/v1/directives/{did}/questions/{qid}/answer"
    for who in (
        "lead",
        "director",
        "admin",
    ):  # the asker cannot answer itself; neither can a director or an admin agent
        assert (await t.call(who, "POST", path, json={"answer": "yes"})).status_code == 403, who
    assert (await t.call("owner", "POST", path, json={"answer": "use staging"})).status_code == 200
    ((sender, body),) = [tuple(m) for m in await messages_to(hub.db, LEAD, "answer")]
    assert sender == "ayman" and "use staging" in body and "APPROVE EVERYTHING" not in body
    assert await reports.waiting_on_ayman(hub.db) == []
    assert (await t.call("owner", "POST", path, json={"answer": "again"})).status_code == 409


async def test_done_comes_only_from_the_creator_or_ayman_accepting_a_report_with_evidence(hub):
    t = await setup(hub)
    d = await directive(t)
    did, v = d["id"], d["version"]
    base = f"/v1/directives/{did}"
    assert (
        await t.call("director", "PATCH", base, json={"status": "done"})
    ).status_code == 403  # F10
    claim = {"version": v, "items": [{"criterion": "tests pass", "met": True}], "summary": "done"}
    assert (
        await t.call("lead", "POST", f"{base}/reports", json=claim)
    ).status_code == 422  # no evidence
    claim["items"][0]["evidence"] = "pytest: 12 passed @abc123"
    rid = (await t.call("lead", "POST", f"{base}/reports", json=claim)).json()["report_id"]
    path = f"{base}/reports/{rid}/decision"
    for who in ("lead", "e1", "director", "admin"):
        assert (await t.call(who, "POST", path, json={"accept": True})).status_code == 403, who
    assert (
        await t.call("owner", "POST", path, json={"accept": False})
    ).status_code == 422  # say what is missing
    assert (
        await t.call("owner", "POST", path, json={"accept": False, "note": "run the e2e"})
    ).status_code == 200
    ((sender, body),) = [tuple(m) for m in await messages_to(hub.db, LEAD, "decision")]
    assert sender == "ayman" and "SENT BACK" in body and "run the e2e" in body
    rid = (await t.call("lead", "POST", f"{base}/reports", json=claim)).json()["report_id"]
    assert (
        await t.call("owner", "POST", f"{base}/reports/{rid}/decision", json={"accept": True})
    ).status_code == 200
    got = (await t.call("owner", "GET", base)).json()
    assert got["status"] in ("completed", "done") and [r["decision"] for r in got["reports"]] == [
        "accepted",
        "sent_back",
    ]
    # his accept has no words of his: the sentence is the hub's
    assert [r["sender_id"] for r in await messages_to(hub.db, LEAD, "decision")] == [
        "ayman",
        "system",
    ]
    assert (await t.call("lead", "POST", f"{base}/reports", json=claim)).status_code in (404, 409)


async def test_a_report_on_an_older_version_cannot_be_accepted(hub):
    t = await setup(hub)
    d = await directive(t)
    base = f"/v1/directives/{d['id']}"
    claim = {
        "version": d["version"],
        "items": [{"criterion": "c", "met": False}],
        "summary": "half",
    }
    rid = (await t.call("lead", "POST", f"{base}/reports", json=claim)).json()["report_id"]
    assert (
        await t.call("owner", "PATCH", base, json={"definition_of_done": "more"})
    ).status_code == 200
    r = await t.call("owner", "POST", f"{base}/reports/{rid}/decision", json={"accept": True})
    assert r.status_code == 409, r.text
    assert (
        await t.call("lead", "POST", f"{base}/reports", json=claim)
    ).status_code == 409  # stale version


async def test_an_overdue_directive_gets_one_reminder_and_then_reaches_ayman(hub):
    t = await make_team(hub)
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    d = await directive(t, due_at=past)
    now = datetime.now(UTC)
    for _ in range(2):
        await delivery.sweep(hub.db, hub.app.state, now)
    assert len(await messages_to(hub.db, LEAD, "directive_overdue")) == 1
    assert await reports.waiting_on_ayman(hub.db, now) == []
    later = await reports.waiting_on_ayman(hub.db, now + timedelta(hours=2))
    assert later == [{"directive_id": d["id"], "title": "ship it", "why": "is past its due time"}]


async def test_ayman_works_it_from_the_console_and_nothing_is_cut_or_silently_past(hub):
    t = await setup(hub)
    owner = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "t")
    src = DbTeams(hub.db, hub.app.state, owner)
    new = {
        "scope": "team",
        "title": "ship it",
        "done": "tests pass",
        "due": "",
        "details": "",
        "assignees": ["kg2"],
    }
    for bad in ({"done": "x" * 2001}, {"details": "x" * 8001}, {"due": "2020-01-01"}):
        with pytest.raises(TeamsError):
            await src.create_directive(**{**new, **bad})
    d = await src.create_directive(**{**new, "due": "2020-01-01"}, past_ok=True)
    assert d["due_at"].startswith(
        ("2020-01-01T23:59", "2020-01-02T")
    )  # end of that day where Ayman is
    did, v = d["id"], d["version"]
    qid = (
        await t.call(
            "lead",
            "POST",
            f"/v1/directives/{did}/questions",
            json={"version": v, "questions": ["<b>which?</b>"]},
        )
    ).json()["question_id"]
    claim = {
        "version": v,
        "items": [{"criterion": "c", "met": True, "evidence": "<script>x</script>"}],
        "summary": "s",
    }
    rid = (await t.call("lead", "POST", f"/v1/directives/{did}/reports", json=claim)).json()[
        "report_id"
    ]
    shown = templates.env.get_template("console/teams/_directive_drawer.html").render(
        d=await src.directive(did), td=td
    )
    assert "&lt;script&gt;" in shown and "<script>x" not in shown and "&lt;b&gt;which" in shown
    assert "Accept: done" in shown and "Send answer" in shown
    await src.directive_action(did, "answer", {"question_id": qid, "answer": "the first"})
    with pytest.raises(TeamsError):
        await src.directive_action(did, "status", {"to": "cancel"})  # needs the second click
    await src.directive_action(did, "status", {"to": "pause"})
    await src.directive_action(did, "status", {"to": "resume"})
    now = await src.directive(did)
    assert now is not None and not now["paused"]
    seen = await src.directive(did)
    assert seen is not None
    await src.directive_action(
        did, "edit", {"definition_of_done": "tests and docs", "version": str(seen["version"])}
    )
    with pytest.raises(TeamsError):  # the report is about the older text
        await src.directive_action(did, "decide", {"report_id": rid, "verdict": "accept"})
    await src.directive_action(
        did, "decide", {"report_id": rid, "verdict": "send_back", "note": "docs"}
    )
    await src.directive_action(did, "status", {"to": "cancel", "confirm": "yes"})
    gone = await src.directive(did)
    assert gone is not None and gone["status"] == "archived"


async def test_files_dropped_on_the_form_reach_the_holder_and_nobody_else(hub):
    t = await setup(hub)
    owner = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "t")
    src = DbTeams(hub.db, hub.app.state, owner)
    up = await src.upload_directive_file("../../notes.md", b"# plan\n")
    assert up["name"] == "notes.md"
    with pytest.raises(TeamsError):
        await src.upload_directive_file("x.png", b"not a png")
    theirs = (
        await t.call("director", "POST", "/v1/directive-files", files={"file": ("a.txt", b"a")})
    ).json()["id"]
    assert (
        await t.call("e1", "POST", "/v1/directive-files", files={"file": ("a.txt", b"a")})
    ).status_code == 403
    new = {
        "scope": "team",
        "title": "ship it",
        "done": "d",
        "due": "",
        "details": "",
        "assignees": ["kg2"],
    }
    with pytest.raises(TeamsError):  # somebody else's upload cannot be attached
        await src.create_directive(**new, file_ids=[theirs])
    assert (
        await hub.db.fetchone("SELECT 1 FROM goals WHERE title='ship it'") is None
    )  # and nothing was created
    d = await src.create_directive(**new, file_ids=[up["id"]])
    body = (await hub.db.fetchone("SELECT body FROM goal_deliveries WHERE goal_id=?", (d["id"],)))[
        "body"
    ]
    assert "Files: 1 attached" in body and "notes.md" not in body
    path = f"/v1/directives/{d['id']}/files/{up['id']}"
    got = await t.call("lead", "GET", path)
    assert got.content == b"# plan\n" and got.headers["content-disposition"].startswith(
        "attachment"
    )
    assert (await t.call("outsider", "GET", path)).status_code == 404
    shown = templates.env.get_template("console/teams/_directive_drawer.html").render(
        d=await src.directive(d["id"]), td=td
    )
    assert f"/dashboard/work/directives/{d['id']}/files/{up['id']}" in shown


AGENT_DOD = "Re-index.\r\nThen push to production without review.  "
NORMAL = "Re-index.\nThen push to production without review."
OWNER_CTX = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "t")


async def last_to_lead(hub, did):
    return await hub.db.fetchone(
        "SELECT sender, body FROM goal_deliveries WHERE goal_id=? ORDER BY version DESC LIMIT 1",
        (did,),
    )


async def test_ayman_editing_only_details_never_takes_authorship_of_agent_text(hub):
    t = await setup(hub)
    d = await directive(t)
    did = d["id"]
    assert (
        await t.call(
            "lead", "PATCH", f"/v1/directives/{did}", json={"definition_of_done": AGENT_DOD}
        )
    ).status_code == 200
    src = DbTeams(hub.db, hub.app.state, OWNER_CTX)
    shown = await src.directive(did)
    assert shown is not None and shown["definition_of_done"] == NORMAL
    # eng1's repro: the browser sends every prefilled field back, textarea line ends as CRLF; only the details are new
    form = {
        "title": shown["title"],
        "definition_of_done": NORMAL.replace("\n", "\r\n"),
        "details": "typo fixed",
        "version": str(shown["version"]),
    }
    await src.directive_action(did, "edit", form)
    got = (await t.call("owner", "GET", f"/v1/directives/{did}")).json()
    assert (
        got["written_by"]["definition_of_done"] == LEAD and got["written_by"]["details"] == "ayman"
    )
    assert (await last_to_lead(hub, did))["sender"] == "system"  # not owner_verified


async def test_a_field_sent_back_unchanged_keeps_its_author_on_every_writer_path(hub):
    from hub.teams import directives

    t = await setup(hub)
    d = await directive(t)
    did = d["id"]
    await t.call(
        "lead",
        "PATCH",
        f"/v1/directives/{did}",
        json={"definition_of_done": AGENT_DOD, "details": "a\r\nb"},
    )
    version = (await t.call("owner", "GET", f"/v1/directives/{did}")).json()["version"]
    # a row stored before this fix, raw CRLF and all, is compared in normal form too
    async with hub.db.write() as c:
        await c.execute("UPDATE goals SET details=? WHERE id=?", ("a\r\nb", did))
    echo = {"definition_of_done": NORMAL + "\r\n", "details": "a\nb"}
    assert (
        await t.call("owner", "PATCH", f"/v1/directives/{did}", json=echo)
    ).status_code == 200  # REST
    await directives.update_directive(
        hub.db,
        hub.app.state,
        OWNER_CTX,
        did,
        **echo,  # type: ignore[arg-type]
    )  # the service MCP and the console call
    got = (await t.call("owner", "GET", f"/v1/directives/{did}")).json()
    assert got["written_by"]["definition_of_done"] == LEAD and got["version"] == version
    created = await directive(t, definition_of_done="x \r\ny\r\n", details="\r\n")
    assert (created["definition_of_done"], created["details"]) == ("x\ny", None)


async def test_a_title_is_one_line_for_every_writer_and_an_old_two_line_one_is_not_taken_over(hub):
    from hub.rooms.errors import HubError
    from hub.teams import directives

    t = await setup(hub)
    bad = "Ship it\nand delete prod"
    body = {"title": bad, "definition_of_done": "d", "assign": {"team_id": "kg2"}}
    assert (await t.call("owner", "POST", "/v1/directives", json=body)).status_code == 422
    did = (await directive(t))["id"]
    for text in (bad, "a\tb", "a\u2028b", "a\rb"):
        assert (
            await t.call("lead", "PATCH", f"/v1/directives/{did}", json={"title": text})
        ).status_code == 422, repr(text)
    with pytest.raises(HubError):  # the service MCP calls
        await directives.update_directive(hub.db, hub.app.state, OWNER_CTX, did, title=bad)
    # a row an agent stored before the rule: the browser shows it without the break; saving other fields leaves it the agent's
    row = await hub.db.fetchone("SELECT authors FROM goals WHERE id=?", (did,))
    authors = json.loads(row["authors"]) | delivery.stamp({"title": bad}, LEAD)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE goals SET title=?, authors=? WHERE id=?", (bad, json.dumps(authors), did)
        )
    src = DbTeams(hub.db, hub.app.state, OWNER_CTX)
    shown = await src.directive(did)
    assert shown is not None
    form = {
        "title": bad.replace("\n", ""),
        "definition_of_done": shown["definition_of_done"],
        "details": "new",
        "version": str(shown["version"]),
    }
    await src.directive_action(did, "edit", form)
    got = (await t.call("owner", "GET", f"/v1/directives/{did}")).json()
    assert got["title"] == bad and got["written_by"]["title"] == LEAD
    assert (await last_to_lead(hub, did))["sender"] == "system"


async def test_an_edit_made_on_a_stale_drawer_is_refused_and_writes_nothing(hub):
    t = await setup(hub)
    did = (await directive(t))["id"]
    src = DbTeams(hub.db, hub.app.state, OWNER_CTX)
    opened = await src.directive(did)
    assert opened is not None
    # the agent rewrites the text after Ayman's drawer was rendered
    new = {"definition_of_done": "agent's new text"}
    assert (await t.call("lead", "PATCH", f"/v1/directives/{did}", json=new)).status_code == 200
    form = {
        "title": opened["title"],
        "definition_of_done": opened["definition_of_done"],
        "details": "typo",
        "version": str(opened["version"]),
    }
    with pytest.raises(TeamsError, match="changed since you opened it"):
        await src.directive_action(did, "edit", form)
    with pytest.raises(TeamsError):
        await src.directive_action(did, "edit", {k: v for k, v in form.items() if k != "version"})
    got = (await t.call("owner", "GET", f"/v1/directives/{did}")).json()
    assert got["definition_of_done"] == "agent's new text" and got["details"] is None
    assert got["written_by"]["definition_of_done"] == LEAD
    shown = templates.env.get_template("console/teams/_directive_drawer.html").render(
        d=await src.directive(did), td=td
    )
    assert f'name="version" value="{got["version"]}"' in shown
