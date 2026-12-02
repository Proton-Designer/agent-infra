# ruff: noqa: F811
"""TEAM-CONTROLS: one run per click (the same action again returns it, another is refused with 409), the controls show the run
in progress and why one failed, and Archive / Delete need their confirm (Delete: the team's name typed)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tests.console.test_console import HX, login
from tests.teams.conftest import Team, hub, make_team  # noqa: F401

pytestmark = pytest.mark.asyncio
NAME = "Knowledge Graph 2.0"
CONTROLS = "/dashboard/fragments/teams/kg2/controls"
HIERARCHY = "/dashboard/fragments/teams/kg2/hierarchy"


async def runs(t: Team) -> list[tuple[str, str]]:
    rows = await t.hub.db.fetchall(
        "SELECT run_id, action FROM provision_runs WHERE team_id='kg2' AND step='_run' AND state='requested' ORDER BY at, rowid"
    )
    return [(r["run_id"], r["action"]) for r in rows]


async def host(
    t: Team, run: str, result: str = "succeeded", steps: Any = (), detail: str | None = None
):
    assert (await t.call("owner", "POST", f"/v1/provision-runs/{run}/claim")).status_code == 200
    for name, state, said in steps:
        body = {"step": name, "state": state, "detail": said}
        assert (
            await t.call("owner", "POST", f"/v1/provision-runs/{run}/steps", json=body)
        ).status_code == 200
    r = await t.call(
        "owner",
        "POST",
        f"/v1/provision-runs/{run}/finish",
        json={"state": result, "detail": detail},
    )
    assert r.status_code == 200, r.text


async def running_team(hub) -> tuple[Team, Any]:
    t = await make_team(hub)
    for run, _ in await runs(t):
        await host(t, run)  # the create run: the team is provisioned and running
    return t, await login(hub)


async def act(c, action: str):
    return await c.post(f"/dashboard/agents/teams/kg2/{action}", headers=HX)


async def test_the_same_click_again_is_the_same_run_and_another_action_is_refused(hub):
    t, c = await running_team(hub)
    before = len(await runs(t))
    first = await t.call("owner", "POST", "/v1/teams/kg2/stop")
    again = await t.call("owner", "POST", "/v1/teams/kg2/stop")
    assert (
        first.status_code == again.status_code
        and first.json()["run"]["id"] == again.json()["run"]["id"]
    )
    r = await act(c, "stop")
    assert r.status_code == 200 and len(await runs(t)) == before + 1
    r = await act(c, "pause")
    assert (
        r.status_code == 409
        and "stop is still in progress" in r.text
        and len(await runs(t)) == before + 1
    )
    run = first.json()["run"]["id"]
    assert (await t.call("owner", "POST", f"/v1/provision-runs/{run}/claim")).status_code == 200
    assert (await act(c, "stop")).status_code == 200 and len(
        await runs(t)
    ) == before + 1  # running counts too
    await t.call("owner", "POST", f"/v1/provision-runs/{run}/finish", json={"state": "succeeded"})
    assert (await act(c, "start")).status_code == 200 and len(await runs(t)) == before + 2


async def test_two_clicks_at_once_make_one_run(hub):
    t, c = await running_team(hub)
    before = len(await runs(t))
    got = await asyncio.gather(*(act(c, "stop") for _ in range(5)))
    assert [r.status_code for r in got] == [200] * 5 and len(await runs(t)) == before + 1


async def age(t: Team) -> None:
    """Eleven minutes pass: every row moves back together, so their order stays."""
    async with t.hub.db.write() as w:
        await w.execute(
            "UPDATE provision_runs SET at=strftime('%Y-%m-%dT%H:%M:%fZ', at, '-11 minutes')"
        )


async def listed(t: Team) -> list[str]:
    got = await t.call("owner", "GET", "/v1/provision-runs?state=requested&host=mini")
    return [r["id"] for r in got.json()["runs"]]


@pytest.mark.parametrize(
    "who_looks_first", ["host_claims", "host_lists", "owner_reloads", "owner_clicks"]
)
async def test_an_expired_request_is_cancelled_for_good_and_never_runs(hub, who_looks_first):
    t, c = await running_team(hub)
    assert (await act(c, "stop")).status_code == 200
    run = (await runs(t))[-1][0]
    await age(t)

    async def claim() -> int:
        return (await t.call("owner", "POST", f"/v1/provision-runs/{run}/claim")).status_code

    if who_looks_first == "host_claims":
        assert await claim() == 409
    elif who_looks_first == "host_lists":
        assert run not in await listed(t)
    elif who_looks_first == "owner_reloads":
        assert "The stop was cancelled" in (await c.get(CONTROLS)).text
    else:
        assert (await act(c, "pause")).status_code == 200
    assert await claim() == 409 and run not in await listed(t)
    state = (await t.call("owner", "GET", f"/v1/provision-runs/{run}")).json()
    assert state.get("run", state)["state"] == "cancelled"
    if who_looks_first != "owner_clicks":
        page = (await c.get(CONTROLS)).text
        assert (
            "The stop was cancelled (no host took it within 10 minutes). It will not run." in page
        )
        assert 'data-qa="team-stop"' in page and "every 1s" not in page
        assert (await act(c, "stop")).status_code == 200 and (await runs(t))[-1][
            0
        ] != run  # a fresh one


@pytest.mark.parametrize("kind", ["archive", "delete"])
async def test_an_archive_or_delete_never_expires_off_the_page(hub, kind):
    t, c = await running_team(hub)
    url, form = (
        "/dashboard/agents/teams/kg2/remove",
        {"kind": kind, "confirm": "yes", "typed": NAME},
    )
    assert (await c.post(url, data=form, headers=HX)).status_code == 200
    run, before = (await runs(t))[-1][0], len(await runs(t))
    await age(t)
    page = (await c.get(CONTROLS)).text
    doing = {"archive": "Archiving…", "delete": "Deleting…"}[kind]
    assert doing in page and "data-post" not in page and "mini has not picked this up yet." in page
    assert (await act(c, "stop")).status_code == 409
    assert (await c.post(url, data=form, headers=HX)).status_code == 409 and len(
        await runs(t)
    ) == before
    assert run in await listed(t)  # what is shown is what will happen
    assert (await t.call("owner", "POST", f"/v1/provision-runs/{run}/claim")).status_code == 200


async def test_stopping_a_team_no_host_set_up_calls_off_its_waiting_create(hub):
    t = await make_team(hub)
    create = (await runs(t))[-1][0]
    assert (await t.call("owner", "POST", "/v1/teams/kg2/stop")).json()["team"][
        "status"
    ] == "stopped"
    assert create not in await listed(t)
    assert (await t.call("owner", "POST", f"/v1/provision-runs/{create}/claim")).status_code == 409


async def test_a_create_no_host_has_taken_does_not_block_stop_but_a_taken_one_does(hub):
    t = await make_team(hub)
    create = (await runs(t))[-1][0]
    c = await login(hub)
    assert (await t.call("owner", "POST", f"/v1/provision-runs/{create}/claim")).status_code == 200
    r = await act(c, "stop")
    assert r.status_code == 409 and "create is still in progress" in r.text
    other = await make_team(hub, team_id="kg3", name="Second team")
    assert (await other.call("owner", "POST", "/v1/teams/kg3/stop")).json()["team"][
        "status"
    ] == "stopped"


async def test_the_controls_show_the_run_in_progress_then_why_it_failed(hub):
    t, c = await running_team(hub)
    page = (await c.get(CONTROLS)).text
    assert 'data-busy="Stopping…"' in page and "every 1s" not in page
    r = await act(c, "stop")
    assert (
        "Stopping…" in r.text
        and "every 1s" in r.text
        and "data-post" not in r.text
        and "disabled" in r.text
    )
    assert (
        "Stopping…" in (await c.get("/dashboard/agents/teams/kg2")).text
    )  # a reload says the same
    run = (await runs(t))[-1][0]
    await host(t, run, "failed", [("stop", "failed", "tmux <b>gone</b>")])
    page = (await c.get(CONTROLS)).text
    assert (
        "The last stop failed: stop: tmux &lt;b&gt;gone&lt;/b&gt;" in page
        and "every 1s" not in page
    )
    assert 'data-qa="team-start"' in page  # buttons again
    await act(c, "start")
    assert "failed" not in (await c.get(CONTROLS)).text


async def test_archive_and_delete_need_their_confirm_and_the_typed_name(hub):
    t, c = await running_team(hub)
    sheet = (await c.get("/dashboard/agents/teams/kg2/remove?kind=archive")).text
    for said in ("stop the team", "revoke the hub identities", "Keychain", ".agent-team.archived-"):
        assert said in sheet, said
    assert "to the Trash" not in sheet and 'name="typed"' not in sheet
    sheet = (await c.get("/dashboard/agents/teams/kg2/remove?kind=delete")).text
    assert (
        "to the Trash" in sheet and f'data-match="{NAME}"' in sheet and " disabled data-qa" in sheet
    )
    url, before = "/dashboard/agents/teams/kg2/remove", len(await runs(t))
    for form in (
        {"kind": "archive"},
        {"kind": "delete", "confirm": "yes"},
        {"kind": "delete", "confirm": "yes", "typed": NAME.lower()},
        {"kind": "wipe", "confirm": "yes", "typed": NAME},
    ):
        r = await c.post(url, data=form, headers=HX)
        assert r.status_code == 422 and "Nothing changed" in r.text, form
    assert len(await runs(t)) == before
    assert (await c.post(url, data={"kind": "archive", "confirm": "yes"})).status_code in (
        401,
        403,
    )  # no CSRF header
    r = await t.hub.client.post(
        url, data={"kind": "archive", "confirm": "yes"}, headers=t.h("owner")
    )
    assert (
        r.status_code != 200 and len(await runs(t)) == before
    )  # a token is not the owner's session


async def test_delete_waits_for_a_pending_run_shows_its_steps_and_says_why_the_folder_stayed(hub):
    t, c = await running_team(hub)
    url, form = (
        "/dashboard/agents/teams/kg2/remove",
        {"kind": "delete", "confirm": "yes", "typed": NAME},
    )
    await act(c, "stop")
    r = await c.post(url, data=form, headers=HX)
    assert r.status_code == 409 and "stop is still in progress" in r.text
    await host(t, (await runs(t))[-1][0])
    r = await c.post(url, data=form, headers=HX)
    assert r.status_code == 200 and "Deleting…" in r.text and 'data-qa="team-delete"' not in r.text
    assert (await runs(t))[-1][1] == "delete"
    assert (await c.post(url, data=form, headers=HX)).status_code == 409  # one is waiting
    assert (await act(c, "start")).status_code == 409
    run = (await runs(t))[-1][0]
    assert (await t.call("owner", "POST", f"/v1/provision-runs/{run}/claim")).status_code == 200
    await t.call(
        "owner", "POST", f"/v1/provision-runs/{run}/steps", json={"step": "stop", "state": "ok"}
    )
    page = (await c.get(CONTROLS)).text
    assert 'data-qa="team-remove-steps"' in page and "<b>stop</b> ok" in page and "every 1s" in page
    kept = {
        "step": "delete",
        "state": "ok",
        "detail": "skipped: work that exists only here (.: stashed changes)",
    }
    await t.call("owner", "POST", f"/v1/provision-runs/{run}/steps", json=kept)
    await t.call(
        "owner",
        "POST",
        f"/v1/provision-runs/{run}/finish",
        json={"state": "succeeded", "team_status": "archived"},
    )
    r = await c.get(CONTROLS)
    assert r.status_code == 200 and 'data-qa="team-archived"' in r.text and "every 1s" not in r.text
    assert (
        "The folder was kept: work that exists only here (.: stashed changes)" in r.text
        and "data-post" not in r.text
    )
    note = (await c.get(HIERARCHY)).text  # the host reported no charter step: no folder is made up
    assert "nothing runs" in note and "The host named no archive folder" in note
    assert "data-tree" not in note and "moved to the Trash" not in note


@pytest.mark.parametrize(
    ("kind", "extra", "said"),
    [
        ("archive", [], "Archive folder on mini: <code>"),
        (
            "delete",
            [("delete", "ok", "moved kg to the Trash (kg-teamdelete-20261128)")],
            "was moved to the Trash on mini, with its archive folder",
        ),
    ],
)
async def test_an_archived_team_says_so_where_its_chart_was(hub, kind, extra, said):
    t, c = await running_team(hub)
    assert "data-tree" in (await c.get(HIERARCHY)).text
    assert "click a node" in (await c.get("/dashboard/agents/teams/kg2")).text
    form = {"kind": kind, "confirm": "yes", "typed": NAME}
    assert (
        await c.post("/dashboard/agents/teams/kg2/remove", data=form, headers=HX)
    ).status_code == 200
    charter = (
        "charter",
        "ok",
        "charter kept in .agent-team.archived-20261128-2; CLAUDE.md block removed",
    )
    run = (await runs(t))[-1][0]
    assert (await t.call("owner", "POST", f"/v1/provision-runs/{run}/claim")).status_code == 200
    for name, state, detail in [charter, *extra]:
        body = {"step": name, "state": state, "detail": detail}
        await t.call("owner", "POST", f"/v1/provision-runs/{run}/steps", json=body)
    finish = {"state": "succeeded", "team_status": "archived"}
    assert (
        await t.call("owner", "POST", f"/v1/provision-runs/{run}/finish", json=finish)
    ).status_code == 200
    note = (await c.get(HIERARCHY)).text
    assert "<b>Archived today, nothing runs.</b>" in note and said in note
    assert ".agent-team.archived-20261128-2</code>" in note and "data-tree" not in note
    assert "click a node" not in (await c.get("/dashboard/agents/teams/kg2")).text


async def test_a_team_no_host_set_up_is_archived_in_records_only(hub):
    await make_team(hub)
    c = await login(hub)
    form = {"kind": "archive", "confirm": "yes"}
    assert (
        await c.post("/dashboard/agents/teams/kg2/remove", data=form, headers=HX)
    ).status_code == 200
    note = (await c.get(HIERARCHY)).text
    assert "Only the hub's records were archived: nothing on mini was changed" in note


async def test_the_pending_list_is_not_filled_by_finished_runs(hub):
    t, c = await running_team(hub)
    async with t.hub.db.write() as w:
        for i in range(120):
            for state in ("requested", "succeeded"):
                await w.execute(
                    "INSERT INTO provision_runs(id, team_id, run_id, action, step, state, detail, at) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        f"x{i}{state}",
                        "kg2",
                        f"old{i}",
                        "stop",
                        "_run",
                        state,
                        "{}",
                        "2026-01-01T00:00:00.000Z",
                    ),
                )
    await act(c, "stop")
    got = (await t.call("owner", "GET", "/v1/provision-runs?state=requested&host=mini")).json()[
        "runs"
    ]
    assert [r["action"] for r in got] == ["stop"]


async def stopped_team(hub) -> tuple[Team, Any]:
    t, c = await running_team(hub)
    assert (await act(c, "stop")).status_code == 200
    await host(t, (await runs(t))[-1][0], "succeeded")
    return t, c


async def test_stop_and_pause_say_what_they_mean_and_a_stopped_team_offers_resume(hub):
    """TEAMS-STOP-RESUME: Pause = hold work, keep open; Stop = close everything; a stopped team's button is Resume."""
    t, c = await running_team(hub)
    page = (await c.get(CONTROLS)).text
    assert "Pause = hold work, keep everything open" in page and "Stop = close everything" in page
    assert ">Pause<" in page and ">Stop<" in page
    # Ayman 2026-12-01: the meanings live on the buttons (hover/focus), never as a full-width line that splits the
    # header into two rows
    assert 'data-qa="team-pause-vs-stop"' not in page
    assert 'title="Pause = hold work, keep everything open"' in page
    assert 'title="Stop = close everything: no terminal or process is left running"' in page
    assert (await act(c, "stop")).status_code == 200
    await host(t, (await runs(t))[-1][0], "succeeded")
    page = (await c.get(CONTROLS)).text
    assert 'data-qa="team-start"' in page and ">Resume<" in page and ">Start<" not in page
    assert "disabled" not in page.split('data-qa="team-start"')[1].split(">")[0]
    assert "Bring the same team back" in page


async def test_a_failed_team_offers_retry_not_start(hub):
    t, c = await running_team(hub)
    assert (await act(c, "stop")).status_code == 200
    await host(t, (await runs(t))[-1][0], "failed", [("stop", "failed", "x")])
    async with t.hub.db.write() as w:
        await w.execute("UPDATE teams SET status='failed' WHERE id='kg2'")
    page = (await c.get(CONTROLS)).text
    assert ">Retry<" in page and ">Start<" not in page and ">Resume<" not in page


async def test_the_buttons_wait_while_the_teams_machine_is_asleep(hub, monkeypatch):
    from hub.console import team_down

    t, c = await stopped_team(hub)
    monkeypatch.setattr(team_down, "asleep_machine", lambda team: "MacBook")
    page = (await c.get(CONTROLS)).text
    button = page.split('data-qa="team-start"')[1].split(">")[0]
    assert "disabled" in button and ">Resume<" in page
    assert "MacBook is asleep: resume when it is open" in page


async def test_a_running_team_on_a_sleeping_machine_has_pause_and_stop_disabled(hub, monkeypatch):
    from hub.console import team_down

    t, c = await running_team(hub)
    monkeypatch.setattr(team_down, "asleep_machine", lambda team: "MacBook")
    page = (await c.get(CONTROLS)).text
    for name in ("pause", "stop"):
        assert "disabled" in page.split(f'data-qa="team-{name}"')[1].split(">")[0]
    assert "MacBook is asleep: pause or stop when it is open" in page
    assert "MacBook is asleep: stop when it is open" in page  # on the button itself


def test_the_asleep_helper_reads_the_liveness_state():
    from hub.console import team_down

    assert team_down.asleep_machine({"status": "stopped", "host": "macbook"}) == ""
    assert team_down.asleep_machine({"state": {"key": "running"}, "host": "macbook"}) == ""
    down = {"state": {"key": "down"}, "host": "macbook"}
    assert team_down.asleep_machine(down) == "MacBook"
    assert team_down.asleep_machine({"state": {"key": "down"}, "host": "studio-1"}) == "studio-1"
