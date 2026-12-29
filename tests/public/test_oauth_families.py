"""One sign-in is one family: whatever ends one leaves the agent's others alone, and Ayman hears of it once, when the last is gone."""

import asyncio
import json
from datetime import datetime, timedelta

import pytest

from hub.agents import personas
from hub.app import create_app
from hub.auth.tokens import in_seconds, issue_token
from hub.config import Settings
from hub.console import agents as console_agents
from hub.messages import attention, system_posts
from hub.oauth import families, service, slots
from tests.public.test_cloud_slots import whoami
from tests.public.test_oauth import CB, CLIENT, INIT, MCP_HDR, ORIGIN, rig

__all__ = ["rig"]

BRAIN = f"{ORIGIN}/brain/mcp"
APPS = {
    "claude_app": "claude.ai",
    "chatgpt": "ChatGPT",
    "gemini": "Gemini",
    "perplexity": "Perplexity",
}


async def refresh(rig, token, client=CLIENT, **over):
    return await rig.client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": token, "client_id": client, **over},
    )


async def status(rig, tokens, path="/mcp"):
    hdr = {"Authorization": f"Bearer {tokens['access_token']}", **MCP_HDR}
    return (await rig.client.post(path, json=INIT, headers=hdr)).status_code


async def sign_in(rig, resource=f"{ORIGIN}/mcp", client=CLIENT, kind="claude_app", **over):
    rid, secret, _ = await rig.start(resource=resource, client_id=client)
    await rig.approve(rid, kind=kind)
    r = await rig.exchange(await rig.code(rid, secret), resource=resource, client_id=client, **over)
    assert r.status_code == 200, r.text
    return r.json()


async def register(rig, method="none"):
    """RFC 7591, as Gemini does: (client id, its secret or None)."""
    r = await rig.client.post(
        "/oauth/register",
        json={
            "client_name": "Gemini",
            "redirect_uris": [CB],
            "token_endpoint_auth_method": method,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["client_id"], r.json().get("client_secret")


async def replay(rig, tokens, client=CLIENT):
    """Use a token, use its successor, then present the first one again: a real replay."""
    second = (await refresh(rig, tokens["refresh_token"], client)).json()
    third = (await refresh(rig, second["refresh_token"], client)).json()
    assert (await refresh(rig, tokens["refresh_token"], client)).status_code == 400
    return third


async def told(rig, alert="oauth-disconnected"):
    return [
        r["body"]
        for r in await rig.hub.db.fetchall(
            "SELECT body FROM messages WHERE room_id=? AND json_extract(data,'$.alert') LIKE ? ORDER BY seq",
            (system_posts.OWNER_ROOM, alert + "%"),
        )
    ]


async def audits(rig, action):
    return [
        json.loads(r["detail"])
        for r in await rig.hub.db.fetchall(
            "SELECT detail FROM audit_log WHERE action=? ORDER BY at, id", (action,)
        )
    ]


async def agent_of(rig, client=CLIENT):
    row = await rig.hub.db.fetchone(
        "SELECT agent_id FROM oauth_grants WHERE client_id=? ORDER BY created_at DESC", (client,)
    )
    return row["agent_id"]


async def later(rig, seconds):
    """Let time pass: every stored OAuth time moves back."""
    cols = {
        "oauth_refresh": ("created_at", "used_at", "expires_at"),
        "tokens": ("expires_at",),
        "oauth_clients": ("expires_at",),
    }
    async with rig.hub.db.write() as c:
        for table, names in cols.items():
            for name in names:
                for r in await rig.hub.db.fetchall(
                    f"SELECT rowid AS n, {name} AS at FROM {table} WHERE {name} IS NOT NULL"
                ):
                    at = datetime.fromisoformat(r["at"]) - timedelta(seconds=seconds)
                    await c.execute(
                        f"UPDATE {table} SET {name}=? WHERE rowid=?",
                        (at.isoformat(timespec="milliseconds").replace("+00:00", "Z"), r["n"]),
                    )


DAY = 86400


# ---------------------------------------------------------------- a replay ends its own family only
@pytest.mark.parametrize("kind", APPS)
async def test_a_replay_leaves_every_other_sign_in_of_the_agent_alone(rig, kind):
    """A second device or account, a reconnect, and the Brain address: one agent, one chain each."""
    old = await sign_in(rig, kind=kind)
    device, brain = await sign_in(rig, kind=kind), await sign_in(rig, BRAIN, kind=kind)
    third = await replay(rig, old)
    assert await status(rig, third) == 401 and await status(rig, old) == 401
    assert (await refresh(rig, third["refresh_token"])).status_code == 400
    assert await status(rig, device) == 200 and await status(rig, brain, "/brain/mcp") == 200
    assert rig.brain_took == [await agent_of(rig)]  # it accepted that sign-in, as this agent's
    assert (await refresh(rig, device["refresh_token"])).status_code == 200
    assert (await refresh(rig, brain["refresh_token"])).status_code == 200
    assert await told(rig) == []  # it still works, so there is nothing to reconnect


async def test_a_replay_on_the_brain_address_leaves_the_hub_connector_alone(rig):
    hub_, brain = await sign_in(rig), await sign_in(rig, BRAIN)
    await replay(rig, brain)
    assert await status(rig, hub_) == 200


async def test_a_replay_by_a_client_that_registered_itself_ends_its_family_only(rig):
    cid, _ = await register(rig)
    old, new = (
        await sign_in(rig, client=cid, kind="gemini"),
        await sign_in(rig, client=cid, kind="gemini"),
    )
    await replay(rig, old, cid)
    assert await status(rig, new) == 200


async def test_a_retried_code_ends_at_most_what_it_created(rig):
    live = await sign_in(rig)
    rid, secret, _ = await rig.start()
    await rig.approve(rid)
    code = await rig.code(rid, secret)
    made = (await rig.exchange(code)).json()
    assert (await rig.exchange(code)).status_code == 400
    assert await status(rig, made) == 401
    assert await status(rig, live) == 200 and await told(rig) == []


async def test_a_code_burnt_by_a_failed_exchange_ends_nothing_when_tried_again(rig):
    live = await sign_in(rig)
    rid, secret, _ = await rig.start()
    await rig.approve(rid)
    code = await rig.code(rid, secret)
    assert (await rig.exchange(code, code_verifier="w" * 50)).status_code == 400
    assert (await rig.exchange(code)).status_code == 400
    assert await status(rig, live) == 200
    assert await audits(rig, "oauth.replay") == []


# ---------------------------------------------------------------- a closed family is only refused
@pytest.mark.parametrize("ending", ["disconnected", "replay", "expired"])
async def test_a_token_of_a_closed_family_has_no_side_effect(rig, ending):
    old = await sign_in(rig)
    if ending == "disconnected":
        await rig.client.post("/oauth/revoke", data={"token": old["refresh_token"]})
    elif ending == "replay":
        await replay(rig, old)
    else:
        await later(rig, 31 * DAY)
        await refresh(rig, old["refresh_token"])
    new = await sign_in(
        rig
    )  # Ayman reconnects; a lagging worker of the app still holds the old one
    before = await rig.hub.db.fetchone("SELECT COUNT(*) AS n FROM audit_log")
    for _ in range(2):
        r = await refresh(rig, old["refresh_token"])
        assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert (await rig.hub.db.fetchone("SELECT COUNT(*) AS n FROM audit_log"))["n"] == before["n"]
    assert await status(rig, new) == 200 and len(await told(rig)) == 1


async def bind_slot(rig, slug, agent):
    await slots.create(rig.hub.db, "ayman", slug.title(), "claude_app", slug)
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE cloud_slots SET agent_id=? WHERE slug=?", (agent, slug))


async def test_after_finish_move_the_old_connector_cannot_cut_the_new_address(rig):
    """Duet: signed in on the shared address and on its own. The old connector stays switched on in the app and refreshes."""
    plain = await sign_in(rig)
    await bind_slot(rig, "duet", await agent_of(rig))
    own = await sign_in(rig, f"{ORIGIN}/a/duet/mcp")
    await whoami(rig, "/a/duet/mcp", own)
    await slots.finish_move(rig.hub.db, "ayman", "duet")
    assert await status(rig, plain) == 401
    for _ in range(2):
        assert (await refresh(rig, plain["refresh_token"])).status_code == 400
    assert await status(rig, own, "/a/duet/mcp") == 200 and await told(rig) == []


async def test_finish_move_before_the_new_address_was_used_is_refused(rig):
    plain = await sign_in(rig)
    await bind_slot(rig, "duet", await agent_of(rig))
    with pytest.raises(slots.SlotError, match="not yet"):
        await slots.finish_move(rig.hub.db, "ayman", "duet")
    assert await status(rig, plain) == 200 and await told(rig) == []


# ---------------------------------------------------------------- the app signs out (RFC 7009)
async def test_signing_out_with_the_refresh_token_ends_the_access_token_at_once(rig):
    first, other = await sign_in(rig), await sign_in(rig)
    second = (await refresh(rig, first["refresh_token"])).json()
    r = await rig.client.post("/oauth/revoke", data={"token": second["refresh_token"]})
    assert r.status_code == 200
    assert await status(rig, second) == 401 and await status(rig, first) == 401
    assert await status(rig, other) == 200 and await told(rig) == []
    await rig.client.post("/oauth/revoke", data={"token": other["refresh_token"]})
    [line] = await told(rig)
    assert "the app signed out" in line


async def test_signing_out_with_the_access_token_ends_only_that_token(rig):
    t = await sign_in(rig)
    await rig.client.post("/oauth/revoke", data={"token": t["access_token"]})
    assert await status(rig, t) == 401 and await told(rig) == []
    assert (await refresh(rig, t["refresh_token"])).status_code == 200


# ---------------------------------------------------------------- Ayman is told once, whatever ended it
@pytest.mark.parametrize("kind,app", APPS.items())
@pytest.mark.parametrize("ending", ["replay", "code", "disconnected", "expired", "idle"])
async def test_the_last_ending_is_told_once_with_its_reason_and_its_personas(
    rig, monkeypatch, kind, app, ending
):
    monkeypatch.setattr(personas, "ON", True)
    rid, secret, _ = await rig.start()
    await rig.approve(rid, kind=kind)
    code = await rig.code(rid, secret)
    t = (await rig.exchange(code)).json()
    for name in ("alfred", "malachi"):
        await personas.create(rig.hub.db, "ayman", name, await agent_of(rig))
    if ending == "replay":
        await replay(rig, t)
    elif ending == "code":
        await rig.exchange(code)
    elif ending == "disconnected":
        await rig.client.post("/oauth/revoke", data={"token": t["refresh_token"]})
    else:
        await later(rig, 31 * DAY)
        if ending == "expired":  # the app comes back after a month; "idle" = it never does
            assert (await refresh(rig, t["refresh_token"])).status_code == 400
    await families.sweep(rig.hub.db)
    await families.sweep(rig.hub.db)
    await refresh(rig, t["refresh_token"])
    [line] = await told(rig)
    assert app in line and "alfred, malachi" in line
    words = {"replay": "used again", "code": "used twice", "disconnected": "signed out"}
    assert words.get(ending, "not used for 30 days") in line
    [shared] = await rig.hub.db.fetchall(
        "SELECT body FROM messages WHERE room_id=? AND body LIKE '%cloud connector%'",
        (system_posts.OPS_ROOM,),
    )
    assert "alfred" not in shared["body"]  # every agent reads #ops


async def test_an_old_sign_in_that_runs_out_is_silent_while_a_newer_one_lives(rig):
    await sign_in(rig)
    await later(rig, 20 * DAY)
    new = await sign_in(rig)
    await later(rig, 11 * DAY)
    await families.sweep(rig.hub.db)
    assert await told(rig) == [] and await told(rig, "oauth-expiring") == []
    assert [d["reason"] for d in await audits(rig, "oauth.ended")] == ["expired"]
    assert (await refresh(rig, new["refresh_token"])).status_code == 200


async def test_sign_ins_that_run_out_together_are_one_message(rig):
    await sign_in(rig)
    await sign_in(rig, BRAIN)
    await later(rig, 31 * DAY)
    await families.sweep(rig.hub.db)
    await families.sweep(rig.hub.db)
    assert len(await told(rig)) == 1


async def test_a_replay_with_an_old_sign_in_not_yet_swept_is_one_message(rig):
    await sign_in(rig)
    await later(rig, 31 * DAY)
    await replay(rig, await sign_in(rig))
    await families.sweep(rig.hub.db)
    [line] = await told(rig)
    assert "used again" in line


async def test_running_out_is_announced_once_some_days_ahead_and_again_only_for_a_new_period(rig):
    t = await sign_in(rig)
    await later(rig, 24 * DAY)
    await families.sweep(rig.hub.db)
    assert await told(rig, "oauth-expiring") == []
    await later(rig, 2 * DAY)
    for _ in range(3):
        await families.sweep(rig.hub.db)
    [line] = await told(rig, "oauth-expiring")
    assert "runs out on" in line and await told(rig) == []
    await refresh(rig, t["refresh_token"])  # it was used again: another 30 days
    await families.sweep(rig.hub.db)
    assert len(await told(rig, "oauth-expiring")) == 1
    await later(rig, 26 * DAY)
    await families.sweep(rig.hub.db)
    assert len(await told(rig, "oauth-expiring")) == 2


async def test_an_ending_interrupts_and_the_early_word_does_not(rig, monkeypatch):
    monkeypatch.setattr(attention, "ON", True)
    await sign_in(rig)
    await later(rig, 26 * DAY)
    await families.sweep(rig.hub.db)
    await later(rig, 5 * DAY)
    await families.sweep(rig.hub.db)
    rows = await rig.hub.db.fetchall(
        "SELECT cls, source FROM attention_items WHERE subject_key LIKE 'oauth-%' ORDER BY seq"
    )
    # no source: not one of the hub's own alarms, so his quiet hours hold it until morning
    assert [(r["cls"], r["source"]) for r in rows] == [("report", None), ("interrupt", None)]


async def test_a_connection_ayman_revoked_himself_is_not_reported_back_to_him(rig):
    t = await sign_in(rig)
    await sign_in(rig, BRAIN)
    await service.revoke_connection(rig.hub.db, "ayman", await agent_of(rig))
    await families.sweep(rig.hub.db)
    assert (await refresh(rig, t["refresh_token"])).status_code == 400
    assert await told(rig) == []
    assert [d["reason"] for d in await audits(rig, "oauth.ended")] == ["revoked", "revoked"]


async def test_the_running_hub_finds_an_idle_sign_in_by_itself(rig, tmp_path):
    await sign_in(rig)
    await later(rig, 31 * DAY)
    path = tmp_path / "copy.db"
    await rig.hub.db.fetchall("PRAGMA wal_checkpoint(TRUNCATE)")
    path.write_bytes((tmp_path / "hub.db").read_bytes())
    app = create_app(Settings(db_path=str(path), reaper_interval_s=3600, public_oauth_enabled=True))
    async with app.router.lifespan_context(app):
        for _ in range(100):
            rows = await app.state.db.fetchall(
                "SELECT 1 FROM messages WHERE body LIKE '%not used for 30 days%'"
            )
            if rows:
                break
            await asyncio.sleep(0.05)
    assert len(rows) == 1


# ---------------------------------------------------------------- what must not go unnoticed, and what must not flood
async def quiet_lines(rig, like="%"):
    """What he was sent that does not push (class report)."""
    return [
        r["body"]
        for r in await rig.hub.db.fetchall(
            "SELECT m.body FROM messages m JOIN attention_items a ON a.seq=m.seq WHERE m.room_id=? AND a.cls='report'"
            " AND a.subject_key LIKE ? ORDER BY m.seq",
            (system_posts.OWNER_ROOM, like),
        )
    ]


@pytest.mark.parametrize("ending", ["replay", "code"])
async def test_a_replay_is_told_without_a_push_while_another_sign_in_lives(
    rig, monkeypatch, ending
):
    """A copied token must not go unnoticed because the agent happens to have a second sign-in."""
    monkeypatch.setattr(attention, "ON", True)
    await sign_in(rig)
    rid, secret, _ = await rig.start()
    await rig.approve(rid)
    code = await rig.code(rid, secret)
    t = (await rig.exchange(code)).json()
    if ending == "replay":
        await replay(rig, t)
    else:
        await rig.exchange(code)
    await refresh(rig, t["refresh_token"])  # again: nothing more is said
    [line] = await quiet_lines(rig, "oauth-replay:%")
    assert "still works" in line and "used" in line and await told(rig) == []


async def test_an_ordinary_ending_is_silent_while_another_sign_in_lives(rig, monkeypatch):
    monkeypatch.setattr(attention, "ON", True)
    await sign_in(rig)
    t = await sign_in(rig)
    await rig.client.post("/oauth/revoke", data={"token": t["refresh_token"]})
    assert await quiet_lines(rig, "oauth-%") == [] and await told(rig) == []


async def test_the_first_check_on_an_old_database_is_one_line_without_a_push(rig, monkeypatch):
    """Connectors that ran out weeks before the hub began to look are not news: no alarm for each, and one of them never repeats."""
    monkeypatch.setattr(attention, "ON", True)
    monkeypatch.setattr(personas, "ON", True)
    for n, kind in enumerate(APPS):
        cid, _ = await register(rig)
        await sign_in(rig, client=cid, kind=kind)
        if n == 0:
            await personas.create(rig.hub.db, "ayman", "alfred", await agent_of(rig, cid))
    await later(rig, 40 * DAY)
    still = await sign_in(rig)
    for _ in range(3):
        await families.sweep(rig.hub.db)
    rows = await rig.hub.db.fetchall("SELECT cls FROM attention_items WHERE subject_key LIKE 'oauth-%'")  # fmt: skip
    assert [r["cls"] for r in rows] == ["report"]
    [line] = await quiet_lines(rig, "oauth-ran-out%")
    assert all(app in line for app in ("ChatGPT", "Gemini", "Perplexity")) and "alfred" in line
    assert await rig.hub.db.fetchone("SELECT 1 FROM messages WHERE room_id=?", (system_posts.OPS_ROOM,)) is None  # fmt: skip
    assert (await refresh(rig, still["refresh_token"])).status_code == 200


async def test_a_long_gone_sign_in_of_an_agent_that_works_is_closed_in_silence(rig, monkeypatch):
    monkeypatch.setattr(attention, "ON", True)
    await sign_in(rig)
    await later(rig, 40 * DAY)
    await sign_in(rig)
    await families.sweep(rig.hub.db)
    assert await quiet_lines(rig, "oauth-%") == [] and await told(rig) == []


async def test_an_expired_token_is_never_renewed_even_beside_a_live_one(rig):
    """A family should hold one live token. Were there ever two, the expired one is still refused."""
    t = await sign_in(rig)
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE oauth_refresh SET expires_at=?", (in_seconds(-5),))
        await c.execute(
            "INSERT INTO oauth_refresh(id,hash,family,agent_id,client_id,resource,created_at,expires_at)"
            " SELECT 'x','x',family,agent_id,client_id,resource,created_at,? FROM oauth_refresh",
            (in_seconds(DAY),),
        )
    assert (await refresh(rig, t["refresh_token"])).status_code == 400


# ---------------------------------------------------------------- the agent card
async def shown(rig, agent):
    groups = await console_agents.agent_cards(
        rig.hub.db, console_agents.datetime.now(console_agents.UTC)
    )
    [c] = [
        c
        for d in groups["devices"]
        for k in ("agents", "sessions", "services")
        for c in d[k]
        if c["id"] == agent
    ]
    return c["status"], [f["label"] for f in c["flags"]]


@pytest.mark.parametrize("ending", ["replay", "disconnected", "expired", "superseded"])
async def test_the_cards_say_disconnected_until_it_is_connected_again(rig, monkeypatch, ending):
    """The connector's card and that of every chat persona that speaks through it, whatever ended the last sign-in."""
    monkeypatch.setattr(personas, "ON", True)
    t = await sign_in(rig)
    agent = await agent_of(rig)
    await personas.create(rig.hub.db, "ayman", "alfred", agent)
    for a in (agent, "alfred"):
        assert not any("Disconnected" in x for x in (await shown(rig, a))[1])
    if ending == "replay":
        await replay(rig, t)
    elif ending == "disconnected":
        await rig.client.post("/oauth/revoke", data={"token": t["refresh_token"]})
    elif ending == "superseded":
        await bind_slot(rig, "duet", agent)  # as Finish move did before it asked for proof
        async with rig.hub.db.write() as c:
            await families.end_all(c, agent, "superseded", slot="")
    else:
        await later(rig, 31 * DAY)
    for a in (agent, "alfred"):
        status_, flags = await shown(rig, a)
        assert flags[0] == "Disconnected: reconnect in Claude" and status_ == "offline", a
    await sign_in(rig, f"{ORIGIN}/a/duet/mcp" if ending == "superseded" else f"{ORIGIN}/mcp")
    for a in (agent, "alfred"):
        assert not any("Disconnected" in x for x in (await shown(rig, a))[1]), a


async def test_an_agent_that_has_a_token_of_its_own_is_not_called_disconnected(rig):
    t = await sign_in(rig)
    await rig.client.post("/oauth/revoke", data={"token": t["refresh_token"]})
    async with rig.hub.db.write() as c:
        await issue_token(c, await agent_of(rig), in_seconds(DAY))
    assert not any("Disconnected" in x for x in (await shown(rig, await agent_of(rig)))[1])


# ---------------------------------------------------------------- a registered client and its secret
async def test_a_pruned_client_cannot_refresh_without_its_secret(rig):
    cid, secret = await register(rig, "client_secret_post")
    t = await sign_in(rig, client=cid, kind="gemini", client_secret=secret)
    async with rig.hub.db.write() as c:
        await c.execute("DELETE FROM oauth_clients WHERE client_id=?", (cid,))
    for over in ({}, {"client_secret": "guess"}):
        r = await refresh(rig, t["refresh_token"], cid, **over)
        assert r.status_code == 401 and r.json()["error"] == "invalid_client"


async def test_a_client_past_its_year_is_kept_while_a_sign_in_of_it_lives(rig):
    cid, secret = await register(rig, "client_secret_post")
    t = await sign_in(rig, client=cid, kind="gemini", client_secret=secret)
    idle, _ = await register(rig)
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE oauth_clients SET expires_at=?", (in_seconds(-5),))
    await register(rig)  # prunes
    left = {
        r["client_id"] for r in await rig.hub.db.fetchall("SELECT client_id FROM oauth_clients")
    }
    assert cid in left and idle not in left
    assert (await refresh(rig, t["refresh_token"], cid)).status_code == 401
    r = await refresh(rig, t["refresh_token"], cid, client_secret=secret)
    assert r.status_code == 200
    row = await rig.hub.db.fetchone(
        "SELECT expires_at FROM oauth_clients WHERE client_id=?", (cid,)
    )
    assert row["expires_at"] > in_seconds(364 * DAY)  # use extends it


# ---------------------------------------------------------------- how long after its first use a token came back
async def test_every_replay_and_retry_records_the_gap(rig):
    t = await sign_in(rig)
    await refresh(rig, t["refresh_token"])
    await later(rig, 90)
    lost = (await refresh(rig, t["refresh_token"])).json()  # a retry: nothing issued since was used
    await refresh(rig, lost["refresh_token"])
    await later(rig, 30)
    await refresh(rig, t["refresh_token"])  # a replay, 120 s after the token's first use
    [retry] = await audits(rig, "oauth.refresh_retry")
    [again] = await audits(rig, "oauth.replay")
    assert 90 <= retry["gap_s"] < 100 and 120 <= again["gap_s"] < 135
    rid, secret, _ = await rig.start()
    await rig.approve(rid)
    code = await rig.code(rid, secret)
    await rig.exchange(code)
    await later(rig, 45)
    await rig.exchange(code)
    assert 45 <= (await audits(rig, "oauth.replay"))[1]["gap_s"] < 55


# ---------------------------------------------------------------- the Connections panel
async def panel(rig, **params):
    rig.private.cookies.set("hub_session", rig.hub.admin, path="/dashboard")
    return await rig.private.get("/dashboard/fragments/oauth", params=params)


async def test_the_panel_tells_signed_in_from_refreshed_from_really_used(rig, monkeypatch):
    monkeypatch.setattr(personas, "ON", True)
    t = await sign_in(rig)
    await sign_in(rig, BRAIN)
    html = (await panel(rig)).text
    assert "2 live sign-ins" in html and html.count("not refreshed yet") == 2
    assert "last hub tool call: none in the last 30 days" in html
    await refresh(rig, t["refresh_token"])
    html = (await panel(rig)).text
    assert html.count("last refreshed") == 1 and "none in the last 30 days" in html
    agent = await agent_of(rig)
    await personas.create(rig.hub.db, "ayman", "alfred", agent)
    async with rig.hub.db.write() as c:  # a call by a persona is a call of its connector
        await service.audit(c, "alfred", "mcp.send", "x", {"via": agent})
    r = await panel(rig)
    assert "none in the last 30 days" not in r.text
    sig = r.text.split('id="oauth-sig" name="sig" value="')[1].split('"')[0]
    monkeypatch.setattr(families, "last_calls", None)  # the 5 s poll never pays for it
    assert (await panel(rig, sig=sig)).status_code == 204


async def test_the_panel_says_when_no_sign_in_is_left(rig):
    t = await sign_in(rig)
    await rig.client.post("/oauth/revoke", data={"token": t["refresh_token"]})
    html = (await panel(rig)).text
    assert "0 live sign-ins" in html and "reconnect it in its app" in html
