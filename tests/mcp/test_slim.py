"""The short lists lose nothing: the full list is put together again from the short one, by what its `how` line says, and is the same."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from mcp_types import CallToolResult, TextContent

from hub.mcp import compact, slim
from hub.mcp.refused import tight
from hub.teams.reviews import truth
from scripts.tool_tokens import LEAD, ME, TEAM, fill
from tests.mcp.conftest import Env, parse, with_env

FULL = {compact.FORMAT_HEADER: "full"}


@pytest.fixture(autouse=True)
def _live_form(monkeypatch):
    """As the live hub runs. (scripts.tool_tokens sets the environment for a run of its own; here the switch itself is set.)"""
    monkeypatch.setattr(compact, "FORMAT", "compact")
    monkeypatch.setattr(truth, "ON", True)  # fill() sets it: put back after the test
    logging.disable(logging.INFO)
    yield
    logging.disable(logging.NOTSET)


async def both(env: Env, who: str, name: str, **args: Any) -> tuple[Any, Any]:
    async with env.session(who, extra=FULL) as s:
        full = parse(await s.call_tool(name, args))
    async with env.session(who) as s:
        res = await s.call_tool(name, args)
    assert not res.is_error, res.content
    assert parse(res) == res.structured_content  # both halves say the same
    [half] = res.content
    assert isinstance(half, TextContent) and "\n  " not in half.text
    return full, parse(res)


def rough(value: Any) -> Any:
    """What the short form leaves out on purpose: nothing but the parts of a second."""
    return slim._times(value)


def whole(value: Any, like: Any) -> Any:
    """`value` with every field of `like` that it does not show: empty or false."""
    if isinstance(like, dict):
        value = value or {}
        assert not set(value) - set(like), set(value) - set(like)
        return (
            {k: whole(value.get(k), v) for k, v in like.items()}
            if value or any(like.values())
            else like
        )
    if isinstance(like, list):
        value = value or []
        assert len(value) == len(like)
        return [whole(a, b) for a, b in zip(value, like, strict=True)]
    return value if value is not None else like if like in (None, False, "") else "LOST"


@with_env
async def test_nothing_of_a_list_is_lost(env: Env):
    await fill(env)

    full, short = await both(env, ME, "list_pipeline", team=TEAM)
    assert (
        LEAD in short["how"]
        and "outcome completed once its stage is complete" in short["how"]
        and short["counts"] == full["counts"]
        and short["truncated"] == full["truncated"]
    )
    assert [t["id"] for t in short["tasks"]] == [t["id"] for t in full["tasks"]]
    for was, now in zip(rough(full["tasks"]), short["tasks"], strict=True):
        age = was.pop("age_s")
        assert age >= 0 and "age_s is left out: now - created_at" in short["how"]
        state = now.get("state", slim.STATES.get(now["stage"]))
        said = {
            "priority": "normal",
            "created_by": LEAD,
            "updated_at": now["created_at"],
            "team_id": short["team_id"],
            "state": state,
            "outcome": state if now["stage"] == "complete" else None,
            **now,
        }
        assert whole(said, was) == was

    full, short = await both(env, ME, "team_info", team=TEAM)
    was, now = rough(full["team"]), short["team"]
    tree, members = was.pop("hierarchy"), was.pop("members")
    for a, b in zip(members, now.pop("members"), strict=True):
        assert a.pop("ctx")["pct"] is None and a.pop("ctx_pct") is None and "ctx" not in b
        b = {"team_id": now["id"], "pipeline_task": b.get("working_on"), **b}
        assert whole(b, a) == a
    kids = [m["agent_id"] for m in members if m["parent_agent_id"] == tree["agent_id"]]
    assert kids == [c["agent_id"] for c in tree["children"]]
    assert whole(now, was) == was
    assert short["my_role"] == {k: full["my_role"][k] for k in short["my_role"]}
    for a, b in zip(rough(full["open_directives"]), short["open_directives"], strict=True):
        assert whole({"team_id": TEAM, "overdue_days": 0, **b}, a) == a

    full, short = await both(env, ME, "list_agents")
    words = ""
    for a, b in zip(rough(full["agents"]), short["agents"], strict=True):
        name = b.get("display_name", b["id"])
        b = {"display_name": name, "label": name, **b}
        if note := b.get("reach_note"):
            b["reach_note"] = short["reach_notes"].get(note, note).replace("<id>", b["id"])
        if slim.TEAM_WORDS in b.get("purpose", ""):
            words = b["purpose"].partition(slim.TEAM_WORDS)[2]
        elif " of the team " in b.get("purpose", ""):
            b["purpose"] += slim.TEAM_WORDS + words
        assert whole(b, a) == a

    for tool in ("list_rooms", "whoami"):
        full, short = await both(env, ME, tool)
        how = short.get("rooms_how") or short["how"]
        for a, b in zip(full["rooms"], short["rooms"], strict=True):
            n = b.get("name") or ""
            kind = (
                "channel" if n.startswith("#") else "dm" if b["id"].startswith("dm:") else "group"
            )
            said = {"kind": kind, "role": "member", **b}
            if tool == "list_rooms":
                assert "post_policy all" in how and "invite_policy members" in how
                said = {
                    "post_policy": "all",
                    "invite_policy": "members",
                    "member": True,
                    "unread": 0,
                    **said,
                }
            assert whole(said, a) == a


def card(**kw: Any) -> dict[str, Any]:
    return {
        "id": "1",
        "team_id": "t",
        "title": "x",
        "stage": "backlog",
        "state": "submitted",
        "outcome": None,
        "assignee_id": None,
        "priority": "normal",
        "due_at": None,
        "directive_id": None,
        "created_by": "a",
        "created_at": "2027-01-01T00:00:00.100Z",
        "updated_at": "2027-01-01T00:00:00.100Z",
        "age_s": 5,
        "blocker": None,
        **kw,
    }


def test_what_is_not_the_usual_is_said():
    got = slim.cards(
        [
            card(),
            card(id="2"),
            card(id="3", created_by="b", priority="urgent", updated_at="2027-01-01T00:02:00.100Z"),
            card(id="4", stage="complete", state="failed", outcome="failed", priority=None),
            card(id="5", stage="in_progress", state="input_required"),
        ],
        "2027-01-01T00:00:05.000Z",
    )
    plain, _, other, failed, asks = got["tasks"]
    assert plain == {
        "id": "1",
        "title": "x",
        "stage": "backlog",
        "created_at": "2027-01-01T00:00:00Z",
    }
    assert (other["created_by"], other["priority"], other["updated_at"]) == (
        "b",
        "urgent",
        "2027-01-01T00:02:00Z",
    )
    assert (failed["state"], failed["outcome"], failed["priority"]) == ("failed", "failed", "none")
    assert asks["state"] == "input_required"
    assert slim.cards([], "2027-01-01T00:00:05Z")["tasks"] == []


def test_a_known_context_and_a_reason_for_an_unknown_one_stay():
    known = {
        "pct": 61.0,
        "level": "high",
        "label": "61%",
        "source": "self",
        "at": "x",
        "age_s": 9,
        "stale": False,
        "tip": "...",
    }
    assert slim._ctx(known) == {
        "pct": 61.0,
        "level": "high",
        "source": "self",
        "age_s": 9,
        "stale": False,
    }
    none = {"pct": None, "level": "unknown", "tip": "Context: unknown (not reported by this app)"}
    assert slim._ctx(none) == {"tip": none["tip"]}


def test_two_teams_keep_their_own_words_and_a_room_i_am_not_in_says_so():
    def row(id: str, purpose: str) -> dict[str, Any]:
        return {"id": id, "kind": "k", "status": "idle", "purpose": purpose}

    got = slim.agents(
        [
            row("a", "Lead of the team A. The team: one"),
            row("b", "Lead of the team B. The team: one"),
            row("c", "Cook of the team A. The team: one"),
            row("d", "Cook of the team A. The team: two"),
        ]
    )
    assert [r["purpose"] for r in got["agents"]] == [
        "Lead of the team A. The team: one", "Lead of the team B. The team: one", "Cook of the team A.",
        "Cook of the team A. The team: two",
    ]  # fmt: skip
    assert (
        "display_name" not in got["how"]
    )  # an agent from outside is not told of names it never gets
    named = [
        {**row("a", ""), "display_name": n, "label": lab}
        for n, lab in (("a", "a"), ("Ann", "Ann"), ("Ann", "a"), ("Ann", "Ann (a)"), ("a", "b"))
    ]
    shown = [(r.get("display_name"), r.get("label")) for r in slim.agents(named)["agents"]]
    assert shown == [(None, None), ("Ann", None), ("Ann", "a"), ("Ann", "Ann (a)"), (None, "b")]
    room = {
        "id": "r",
        "name": "#r",
        "kind": "channel",
        "topic": None,
        "post_policy": "all",
        "invite_policy": "admins",
        "member": False,
        "role": None,
        "unread": 0,
    }
    assert slim.rooms([room])["rooms"][0]["member"] is False


def test_only_what_the_sdk_indented_is_written_tighter():
    def said(text: str) -> str:
        return tight(CallToolResult(content=[TextContent(type="text", text=text)])).content[0].text

    assert (
        said(json.dumps({"a": ["ä", 1.0, None]}, indent=2, ensure_ascii=False))
        == '{"a":["ä",1.0,null]}'
    )
    for own in ('{"a": 1}', "plain words", "{\n not json", ""):
        assert said(own) == own
