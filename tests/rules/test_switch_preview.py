"""POST /v1/rules/preview-switch: what a switch would change, resolved per agent, writing nothing."""

from __future__ import annotations

from tests.rules.test_api import rig


async def count(db, table: str) -> int:
    row = await db.fetchone(f"SELECT count(*) AS n FROM {table}")  # noqa: S608 (fixed names)
    assert row is not None
    return row["n"]


async def test_only_what_would_really_differ_is_reported_and_nothing_is_written(tmp_path):
    async with rig(tmp_path) as (db, call, *_):
        own = {"scope_kind": "agent", "scope_id": "solo", "rule_key": "compact_at_pct", "value": 40}
        assert (await call("ayman", "POST", "/rulesets/default/rules", json=own)).status_code == 201
        audited = await count(db, "rule_audit")
        r = await call(
            "ayman", "POST", "/preview-switch", json={"target": "all", "ruleset": "overnight-build"}
        )
        got = r.json()
        compact = [c for c in got["changes"] if c["key"] == "compact_at_pct"]
        # solo's own rule is more specific than the mode's platform rule: only the other Claude Code agents change
        assert compact and all((c["before"], c["after"]) == (55, 50) for c in compact)
        assert compact[0]["agents"] == len(
            [a for a in ("agent-hub-eng1", "boss2") if a in got["agents"]]
        )
        asked = {c["key"]: c for c in got["changes"]}
        assert asked["no_questions_to_owner"]["kind"] == "starts"
        assert asked["no_questions_to_owner"]["agents"] == got["count"] == len(got["agents"])
        assert await count(db, "rule_audit") == audited
        assert (await call("ayman", "GET", "/activations")).json()["activations"] == []

        await call(
            "ayman", "POST", "/activate", json={"target": "all", "ruleset": "overnight-build"}
        )
        back = (await call("ayman", "POST", "/preview-switch", json={"target": "all"})).json()
        assert {c["kind"] for c in back["changes"] if c["key"] == "no_questions_to_owner"} == {
            "stops"
        }
        # what is already in force changes nothing
        same = await call(
            "ayman", "POST", "/preview-switch", json={"target": "all", "ruleset": "overnight-build"}
        )
        assert same.json() == {"count": 0, "agents": [], "changes": []}
        for who, body, code in (
            ("solo", {"target": "all"}, 403),
            ("ayman", {"target": "team:ghost"}, 422),
            ("ayman", {"target": "all", "ruleset": "ghost"}, 404),
        ):
            assert (await call(who, "POST", "/preview-switch", json=body)).status_code == code, body
