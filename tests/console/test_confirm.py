"""TASK-065: the second step of every destructive console action is BOUND to the first (HMAC token), plumbing
agents' confirm text says what stops, and a kill switch and its audit row commit in one transaction."""

from __future__ import annotations

import pytest

from hub.console import confirm, security
from tests.console.test_agents import seed as seed_agent
from tests.console.test_cc6 import FakeBridge
from tests.console.test_console import HX, ct_of, fake_probe, login
from tests.console.test_work import seed as seed_work


# ------------------------------------------------------------------ the token itself
def test_two_tokens_minted_in_the_same_second_differ_and_both_work_once():
    a = confirm.mint("revoke", "w1", "ayman", clock=lambda: 5_000_000.0)
    b = confirm.mint("revoke", "w1", "ayman", clock=lambda: 5_000_000.0)
    assert a != b
    assert confirm.check(a, "revoke", "w1", "ayman", clock=lambda: 5_000_000.0)
    assert confirm.check(b, "revoke", "w1", "ayman", clock=lambda: 5_000_000.0)


def test_a_token_is_valid_once_for_exactly_its_action_subject_and_actor():
    t = confirm.mint("revoke", "w1", "ayman")
    assert confirm.check(t, "revoke", "w1", "ayman") is True
    assert confirm.check(t, "revoke", "w1", "ayman") is False  # single use: a replay is refused
    for action, subject, actor in (
        ("rotate", "w1", "ayman"),
        ("revoke", "w2", "ayman"),
        ("revoke", "w1", "mallory"),
    ):
        t = confirm.mint("revoke", "w1", "ayman")
        assert confirm.check(t, action, subject, actor) is False, (action, subject, actor)


def test_expired_forged_and_malformed_tokens_are_refused():
    now = 1_000_000.0
    t = confirm.mint("revoke", "w1", "ayman", clock=lambda: now)
    assert (
        confirm.check(t, "revoke", "w1", "ayman", clock=lambda: now + confirm.TTL_S + 1) is False
    )  # expired
    t = confirm.mint("revoke", "w1", "ayman", clock=lambda: now)
    assert confirm.check(t, "revoke", "w1", "ayman", clock=lambda: now + confirm.TTL_S - 1) is True
    exp, nonce, mac = confirm.mint("revoke", "w1", "ayman", clock=lambda: now).split(".")
    for bad in (
        "",
        "x",
        "123.",
        f"{exp}.{nonce}.{'0' * 32}",  # wrong mac
        f"{int(exp) + 5}.{nonce}.{mac}",  # exp tampered
        f"99999999999.{nonce}.{mac}",  # absurd life
        f"{exp}.{nonce}.{mac[:-1]}",
        f"{exp}.{'f' * 12}.{mac}",  # nonce tampered
        f"{exp}.{mac}",  # old two-part shape
        None,
    ):
        assert confirm.check(bad or "", "revoke", "w1", "ayman", clock=lambda: now) is False, bad


# ------------------------------------------------------------------ routes: confirm=yes alone does nothing
@pytest.mark.asyncio
async def test_revoke_and_rotate_with_confirm_yes_but_no_valid_token_only_show_the_panel(hub):
    tok = await seed_agent(hub, "w1", kind="sdk_worker")
    await seed_agent(hub, "w2", kind="sdk_worker")
    c = await login(hub)
    for action in ("revoke", "rotate"):
        for data in ({"confirm": "yes"}, {"confirm": "yes", "ct": "garbage"}, {"confirm": "yes", "ct": confirm.mint(action, "w2", "ayman")},
                     {"confirm": "yes", "ct": confirm.mint("rotate" if action == "revoke" else "revoke", "w1", "ayman")}):  # fmt: skip
            r = await c.post(f"/dashboard/agents/w1/{action}", headers=HX, data=data)
            assert (
                r.status_code == 200
                and 'name="ct" value=' in r.text
                and "revoked" not in r.text
                and "new-token" not in r.text
            )
    assert (
        await hub.client.get("/v1/agents", headers=hub.h(tok))
    ).status_code == 200  # nothing happened
    panel = await c.post("/dashboard/agents/w1/revoke", headers=HX)
    ct = ct_of(panel.text)
    assert (
        "w1 revoked"
        in (
            await c.post(
                "/dashboard/agents/w1/revoke", headers=HX, data={"confirm": "yes", "ct": ct}
            )
        ).text
    )
    assert (await hub.client.get("/v1/agents", headers=hub.h(tok))).status_code == 401
    # replaying the same token against another agent or action is refused too
    r = await c.post("/dashboard/agents/w2/revoke", headers=HX, data={"confirm": "yes", "ct": ct})
    assert (
        "revoked" not in r.text
        and (await hub.db.fetchone("SELECT revoked_at FROM agents WHERE id='w2'"))["revoked_at"]
        is None
    )


@pytest.mark.asyncio
async def test_toggle_off_and_goal_done_dropped_need_the_token_minted_for_their_panel(hub):
    owner, g1, g2, _ = await seed_work(hub)
    hub.app.state.slack_bridge = FakeBridge()
    c = await login(hub)
    # kill switch
    for data in (
        {"state": "off", "confirm": "yes"},
        {"state": "off", "confirm": "yes", "ct": confirm.mint("toggle-off", "bridge", "ayman")},
    ):
        r = await c.post("/dashboard/security/toggle/ring", headers=HX, data=data)
        assert "Switch off the Spectre ring?" in r.text
    assert not await hub.db.fetchone("SELECT 1 FROM slack_state WHERE key='ring_off' AND value='1'")
    assert not await hub.db.fetchone("SELECT 1 FROM audit_log WHERE action='console.toggle'")
    ct = ct_of(
        (await c.post("/dashboard/security/toggle/ring", headers=HX, data={"state": "off"})).text
    )
    r = await c.post(
        "/dashboard/security/toggle/ring",
        headers=HX,
        data={"state": "off", "confirm": "yes", "ct": ct},
    )
    assert "switched OFF" in r.text
    # turning it back ON stays immediate (no token needed)
    r = await c.post("/dashboard/security/toggle/ring", headers=HX, data={"state": "on"})
    assert "switched OFF" not in r.text
    # goal done / dropped: a token for 'done' does not authorise 'dropped', nor another goal
    gid = g1["id"]
    ct_done = ct_of(
        (
            await c.post(f"/dashboard/work/goals/{gid}/status", data={"status": "done"}, headers=HX)
        ).text
    )
    for status, goal, tok in (
        ("dropped", gid, ct_done),
        ("done", g2["id"], ct_done),
        ("done", gid, ""),
    ):
        r = await c.post(
            f"/dashboard/work/goals/{goal}/status",
            data={"status": status, "confirm": "yes", "ct": tok},
            headers=HX,
        )
        assert "Mark goal" in r.text
        assert (await hub.db.fetchone("SELECT status FROM goals WHERE id=?", (goal,)))[
            "status"
        ] == "active"
    r = await c.post(
        f"/dashboard/work/goals/{gid}/status",
        data={"status": "done", "confirm": "yes", "ct": ct_done},
        headers=HX,
    )
    assert (await hub.db.fetchone("SELECT status FROM goals WHERE id=?", (gid,)))[
        "status"
    ] == "done"


# ------------------------------------------------------------------ plumbing warnings
@pytest.mark.parametrize(
    ("agent", "needle"),
    [("brain-svc", "every Brain tool call"), ("console-brain", "Brain page goes blank"), ("selftest", "daily self-test"),
     ("mini-worker", "#work-queue worker"), ("launcher-mini", "launcher cannot open"), ("node-mini", "hub-node")],
)  # fmt: skip
@pytest.mark.asyncio
async def test_confirm_text_for_plumbing_agents_says_what_stops_working(hub, agent, needle):
    await seed_agent(hub, agent, kind="sdk_worker")
    c = await login(hub)
    rev = (await c.post(f"/dashboard/agents/{agent}/revoke", headers=HX)).text
    rot = (await c.post(f"/dashboard/agents/{agent}/rotate", headers=HX)).text
    assert "Plumbing:" in rev and needle in rev
    assert "Plumbing:" in rot


@pytest.mark.asyncio
async def test_an_ordinary_agent_has_no_plumbing_warning(hub):
    await seed_agent(hub, "w1", kind="claude_code")
    c = await login(hub)
    assert "Plumbing:" not in (await c.post("/dashboard/agents/w1/revoke", headers=HX)).text


# ------------------------------------------------------------------ toggle + audit in one transaction
@pytest.mark.asyncio
async def test_a_kill_switch_and_its_audit_row_commit_together(hub, monkeypatch):
    hub.app.state.console_probe = fake_probe()
    hub.app.state.slack_bridge = FakeBridge()
    await security.set_toggle(hub.db, "ring", True, ("ayman", {"state": "off"}))
    assert (await hub.db.fetchone("SELECT value FROM slack_state WHERE key='ring_off'"))[
        "value"
    ] == "1"
    row = await hub.db.fetchone(
        "SELECT agent_id, target FROM audit_log WHERE action='console.toggle'"
    )
    assert (row["agent_id"], row["target"]) == ("ayman", "ring")

    import hub.auth.audit as audit_mod

    async def boom(*a, **k):
        raise RuntimeError("audit down")

    monkeypatch.setattr(audit_mod, "audit", boom)
    with pytest.raises(RuntimeError):
        await security.set_toggle(hub.db, "bridge", True, ("ayman", {"state": "off"}))
    assert not await hub.db.fetchone(
        "SELECT 1 FROM slack_state WHERE key='bridge_off' AND value='1'"
    )  # rolled back with it


# ------------------------------------------------------------------ TASK-065b
def test_attacker_controlled_token_text_never_raises_and_is_invalid():
    now = 1_000_000.0
    exp, nonce, mac = confirm.mint("revoke", "w1", "ayman", clock=lambda: now).split(".")
    for bad in (
        f"{exp}.{nonce}."
        + "é" * 32,  # compare_digest refuses non-ASCII str (TypeError before 065b)
        f"².{nonce}.{mac}",  # str.isdigit() is True for "²" but int() raises ValueError (before 065b)
        f"１２３.{nonce}.{mac}",  # fullwidth digits
        f"{exp}.{nonce}." + "z" * 32,  # right length, not hex
        f"{exp}.{'g' * 12}.{mac}",
        f"{'9' * 40}.{nonce}.{mac}",
    ):
        assert confirm.verdict(bad, "revoke", "w1", "ayman", clock=lambda: now) == "invalid", bad
        assert confirm.check(bad, "revoke", "w1", "ayman", clock=lambda: now) is False


def test_verdict_tells_a_spent_genuine_token_from_an_invalid_one():
    now = 2_000_000.0
    t = confirm.mint("revoke", "w1", "ayman", clock=lambda: now)
    assert confirm.verdict(t, "revoke", "w1", "ayman", clock=lambda: now) == "ok"
    assert confirm.verdict(t, "revoke", "w1", "ayman", clock=lambda: now) == "used"
    assert (
        confirm.verdict(t, "revoke", "w2", "ayman", clock=lambda: now) == "invalid"
    )  # not "used" for another subject
    exp, nonce, _ = t.split(".")
    assert (
        confirm.verdict(f"{exp}.{nonce}.{'0' * 32}", "revoke", "w1", "ayman", clock=lambda: now)
        == "invalid"
    )


@pytest.mark.asyncio
async def test_a_double_submitted_rotate_keeps_the_shown_token_and_says_already_used(hub):
    await seed_agent(hub, "w1", kind="sdk_worker")
    c = await login(hub)
    ct = ct_of((await c.post("/dashboard/agents/w1/rotate", headers=HX)).text)
    data = {"confirm": "yes", "ct": ct}
    first = await c.post("/dashboard/agents/w1/rotate", headers=HX, data=data)
    assert "ahk_" in first.text and "HX-Reswap" not in first.headers
    n = (await hub.db.fetchone("SELECT COUNT(*) AS n FROM tokens WHERE agent_id='w1'"))["n"]
    second = await c.post("/dashboard/agents/w1/rotate", headers=HX, data=data)
    assert (
        "already used" in second.text
        and "ahk_" not in second.text
        and 'name="ct"' not in second.text
    )
    assert (
        second.headers.get("HX-Reswap") == "none"
    )  # htmx must not swap the note over the shown token
    assert (await hub.db.fetchone("SELECT COUNT(*) AS n FROM tokens WHERE agent_id='w1'"))[
        "n"
    ] == n  # no second rotation


@pytest.mark.asyncio
async def test_replayed_toggle_and_goal_confirms_say_already_used_and_change_nothing_more(hub):
    owner, g1, g2, _ = await seed_work(hub)
    hub.app.state.slack_bridge = FakeBridge()
    c = await login(hub)
    ct = ct_of(
        (await c.post("/dashboard/security/toggle/ring", headers=HX, data={"state": "off"})).text
    )
    d = {"state": "off", "confirm": "yes", "ct": ct}
    assert (
        "switched OFF" in (await c.post("/dashboard/security/toggle/ring", headers=HX, data=d)).text
    )
    r = await c.post("/dashboard/security/toggle/ring", headers=HX, data=d)
    assert (
        "already used" in r.text
        and "switched OFF" in r.text
        and "Switch off the Spectre ring?" not in r.text
    )
    gid = g1["id"]
    ct = ct_of(
        (
            await c.post(
                f"/dashboard/work/goals/{gid}/status", data={"status": "dropped"}, headers=HX
            )
        ).text
    )
    d = {"status": "dropped", "confirm": "yes", "ct": ct}
    await c.post(f"/dashboard/work/goals/{gid}/status", data=d, headers=HX)
    r = await c.post(f"/dashboard/work/goals/{gid}/status", data=d, headers=HX)
    assert "already used" in r.text and "Mark goal" not in r.text and 'class="warn"' in r.text


@pytest.mark.asyncio
async def test_a_denied_confirm_is_audited_without_the_token(hub):
    await seed_agent(hub, "w1", kind="sdk_worker")
    c = await login(hub)
    ct = ct_of((await c.post("/dashboard/agents/w1/revoke", headers=HX)).text)
    await c.post(
        "/dashboard/agents/w1/revoke", headers=HX, data={"confirm": "yes", "ct": "garbage"}
    )
    await c.post(
        "/dashboard/agents/w1/rotate", headers=HX, data={"confirm": "yes", "ct": ct}
    )  # token for another action
    rows = await hub.db.fetchall(
        "SELECT agent_id, target, detail FROM audit_log WHERE action='console.confirm_denied' ORDER BY at"
    )
    assert [r["target"] for r in rows] == ["w1", "w1"] and all(
        r["agent_id"] == "ayman" for r in rows
    )
    assert "invalid" in rows[0]["detail"] and '"action": "revoke"' in rows[0]["detail"].replace(
        '":"', '": "'
    )
    everything = " ".join(str(tuple(r)) for r in await hub.db.fetchall("SELECT * FROM audit_log"))
    assert (
        ct not in everything and "garbage" not in everything and ct.split(".")[2] not in everything
    )
    # step one (no confirm=yes) is not a denial
    await c.post("/dashboard/agents/w1/revoke", headers=HX)
    assert (
        await hub.db.fetchone(
            "SELECT COUNT(*) AS n FROM audit_log WHERE action='console.confirm_denied'"
        )
    )["n"] == 2


def test_every_confirm_form_disables_its_button_while_the_request_is_in_flight():
    import pathlib

    root = (
        pathlib.Path(__file__).resolve().parents[2] / "hub" / "dashboard" / "templates" / "console"
    )
    for name in ("_agent_confirm.html", "_toggle_confirm.html", "_work_board.html"):
        text = (root / name).read_text()
        forms = [ln for ln in text.splitlines() if 'name="confirm"' in ln]
        assert forms and all('hx-disabled-elt="find button"' in ln for ln in forms), name
