"""Reviewer 2, item 5: the security side of the proposed fix (60 s grace that leaves the first pair alive + family-only revocation).
`proposed` is a stand-in for the proposal, patched in for the test only."""

import json

import pytest

from hub.auth.tokens import in_seconds
from hub.db.util import now
from hub.oauth import service
from tests.public.test_oauth import rig
from tests.public.test_repro_B_oauth import alerts, refresh, status

__all__ = ["rig"]


@pytest.fixture
def proposed(monkeypatch):
    """findings-B 5.1 and 5.2 as written: a USED token within 60 s mints a sibling, nothing is revoked; later reuse ends the family."""

    async def within_grace(c, row):
        return [] if row["used_at"] > in_seconds(-60) else None

    monkeypatch.setattr(service, "_lost_successors", within_grace)


async def later(rig, seconds):
    """Shift every OAuth time back, i.e. let `seconds` pass."""
    from datetime import timedelta

    from hub.db.util import now as _n  # noqa: F401

    async with rig.hub.db.write() as c:
        for table, cols in (("oauth_refresh", ("created_at", "used_at", "expires_at")),):
            for r in await rig.hub.db.fetchall(f"SELECT id,{','.join(cols)} FROM {table}"):
                for col in cols:
                    if r[col]:
                        import datetime as dt

                        t = dt.datetime.fromisoformat(r[col].replace("Z", "+00:00")) - timedelta(seconds=seconds)
                        await c.execute(f"UPDATE {table} SET {col}=? WHERE id=?", (t.isoformat(timespec="milliseconds").replace("+00:00", "Z"), r["id"]))


async def test_a_thief_inside_the_grace_is_never_found(rig, proposed):
    first = await rig.tokens()
    mine = (await refresh(rig, first["refresh_token"])).json()
    r = await refresh(rig, first["refresh_token"])  # the thief, 1 s later, with the copied token
    assert r.status_code == 200
    thief = r.json()
    n = 0
    for _ in range(50):  # 50 hourly refreshes on both sides
        await later(rig, 3600)
        a, b = await refresh(rig, mine["refresh_token"]), await refresh(rig, thief["refresh_token"])
        if a.status_code != 200 or b.status_code != 200:
            break
        mine, thief, n = a.json(), b.json(), n + 1
    print("REV5 both sides refreshed", n, "hours; alerts:", await alerts(rig))
    assert n < 50, "two holders live side by side for ever: rotation no longer detects theft"


async def test_today_the_same_theft_is_found_at_once(rig):
    first = await rig.tokens()
    mine = (await refresh(rig, first["refresh_token"])).json()
    assert await status(rig, mine["access_token"]) == 200
    assert (await refresh(rig, first["refresh_token"])).status_code == 400
    assert any("disconnected" in a for a in await alerts(rig))


async def test_disconnect_with_the_refresh_token_leaves_the_access_token_alive(rig):
    """RFC 7009 2.1: revoking a refresh token SHOULD also end the access tokens of the same grant."""
    t = await rig.tokens()
    assert (await rig.client.post("/oauth/revoke", data={"token": t["refresh_token"]})).status_code == 200
    print("REV5 access token after the app disconnected:", await status(rig, t["access_token"]))
    assert await status(rig, t["access_token"]) == 401


async def test_disconnect_with_the_access_token_leaves_the_refresh_token_alive(rig):
    t = await rig.tokens()
    await rig.client.post("/oauth/revoke", data={"token": t["access_token"]})
    r = await refresh(rig, t["refresh_token"])
    print("REV5 refresh after revoking the access token:", r.status_code)


async def test_reconnecting_leaves_the_old_sign_in_alive(rig):
    """With family-only revocation, nothing ends a superseded sign-in any more: how many chains live after 5 reconnects?"""
    for _ in range(5):
        await rig.tokens()
    n = await rig.hub.db.fetchone("SELECT COUNT(DISTINCT family) n FROM oauth_refresh WHERE used_at IS NULL AND revoked_at IS NULL AND expires_at>?", (now(),))
    print("REV5 live chains after 5 sign-ins of one app:", n["n"], json.dumps((await service.connections(rig.hub.db))[0], default=str)[:200])


@pytest.fixture
def one_heir(monkeypatch, proposed):
    """Same grace, plus one rule: once one sibling has been refreshed for longer than the grace, another sibling is a replay."""
    parent: dict[str, str] = {}
    real = service.refresh

    async def refresh_(db, *, token, **kw):
        row = await db.fetchone("SELECT * FROM oauth_refresh WHERE hash=?", (service._h(token),))
        if row and not row["used_at"] and row["hash"] in parent:
            sib = [h for h, p in parent.items() if p == parent[row["hash"]] and h != row["hash"]]
            for h in sib:
                s = await db.fetchone("SELECT used_at FROM oauth_refresh WHERE hash=?", (h,))
                if s["used_at"] and s["used_at"] <= in_seconds(-60):
                    await service._revoke_chain(db, row["agent_id"], row["family"], kw.get("notifier"))
                    raise service.OAuthError("invalid_grant", "sibling replay")
        out = await real(db, token=token, **kw)
        parent[service._h(out["refresh_token"])] = service._h(token)
        return out

    monkeypatch.setattr(service, "refresh", refresh_)


async def test_one_heir_finds_the_thief_at_the_next_refresh(rig, one_heir):
    first = await rig.tokens()
    mine = (await refresh(rig, first["refresh_token"])).json()
    thief = (await refresh(rig, first["refresh_token"])).json()
    await later(rig, 3600)
    assert (await refresh(rig, mine["refresh_token"])).status_code == 200
    await later(rig, 300)
    assert (await refresh(rig, thief["refresh_token"])).status_code == 400
    print("REV5 one heir alerts:", await alerts(rig))
    assert any("disconnected" in a for a in await alerts(rig))


async def test_one_heir_keeps_an_honest_race_alive(rig, one_heir):
    """Two workers race; the shared store keeps the last answer: only one heir is ever used."""
    first = await rig.tokens()
    a = (await refresh(rig, first["refresh_token"])).json()
    b = (await refresh(rig, first["refresh_token"])).json()
    assert await status(rig, a["access_token"]) == 200 and await status(rig, b["access_token"]) == 200
    for _ in range(5):
        await later(rig, 3600)
        r = await refresh(rig, b["refresh_token"])
        assert r.status_code == 200
        b = r.json()
    assert await alerts(rig) == []
