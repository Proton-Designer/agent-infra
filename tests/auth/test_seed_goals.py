"""scripts/seed-goals.py (TASK-053) against the in-process hub: creates the four goals, idempotent by title,
dry-run changes nothing, clear error for a token without hub:goals."""

import importlib.util
from pathlib import Path

from tests.delivery.conftest import hub  # noqa: F401

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "seed-goals.py"
SPEC = importlib.util.spec_from_file_location("seed_goals", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
sg = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sg)


def caller(h, token):
    async def call(method, path, body):
        r = await h.client.request(method, path, headers=h.h(token), json=body)
        return r.status_code, r.json()

    return call


async def titles(h):
    r = await h.client.get("/v1/goals", headers=h.h(h.admin))
    return [g["title"] for g in r.json()["goals"]], r.json()["goals"]


async def test_seeds_four_goals_once(hub):  # noqa: F811
    call = caller(hub, hub.admin)
    made, skipped = await sg.seed(call)
    assert len(made) == 4 and skipped == []
    have, goals = await titles(hub)
    assert sorted(have) == sorted(g["title"] for g in sg.GOALS)
    assert all(g["owner_id"] == "ayman" for g in goals)
    made2, skipped2 = await sg.seed(call)  # idempotent
    assert made2 == [] and len(skipped2) == 4 and len((await titles(hub))[0]) == 4


async def test_only_missing_goals_are_created_and_title_match_ignores_case(hub):  # noqa: F811
    call = caller(hub, hub.admin)
    await call("POST", "/v1/goals", {"title": sg.GOALS[0]["title"].upper()})
    made, skipped = await sg.seed(call)
    assert len(made) == 3 and skipped == [sg.GOALS[0]["title"]]


async def test_dry_run_creates_nothing(hub):  # noqa: F811
    made, _ = await sg.seed(caller(hub, hub.admin), dry_run=True)
    assert len(made) == 4 and (await titles(hub))[0] == []


async def test_token_without_hub_goals_gets_a_clear_error(hub):  # noqa: F811
    old = await hub.make("oldowner", tier="local", scopes=["hub:read", "hub:send"])
    try:
        await sg.seed(caller(hub, old))
    except sg.SeedError as e:
        assert "hub agent grant" in str(e)
    else:
        raise AssertionError("expected SeedError")
    assert (await titles(hub))[0] == []


def test_main_dry_run_needs_no_token_and_a_missing_token_is_exit_2(capsys, monkeypatch):
    assert sg.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert all(g["title"] in out for g in sg.GOALS)
    monkeypatch.delenv("HUB_TOKEN_ADMIN", raising=False)
    assert sg.main([]) == 2
    assert sg.main(["--url", "http://evil.example", "--dry-run"]) == 0  # dry run sends nothing
    monkeypatch.setenv("HUB_TOKEN_ADMIN", "x")
    assert sg.main(["--url", "http://evil.example"]) == 2
