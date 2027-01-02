"""Item 41, the machine's side: a turn that ended as a refusal, and nothing else, is told; never a word of the conversation.

Every line here is made up after the API's documentation: no real refusal was ever seen on this machine."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from hub_teams import refusals
from hub_teams.policies import Policies
from tests.hub_teams.test_adopted import E1, E2, LEAD
from tests.hub_teams.test_identity import IdRig

SECRET = "the secret words of this conversation"
T = "2027-01-02T10:00:0{}.000Z"


def said(n: int, stop: str | None = "end_turn", model: str = "claude-opus-5-6", **more: Any) -> str:
    message = {"model": model, "stop_reason": stop, "content": [{"type": "text", "text": SECRET}]}
    details = more.pop("details", None)
    if details is not None:
        message["stop_details"] = details
    return json.dumps({"type": "assistant", "timestamp": T.format(n), "message": message, **more})


def refusal(n: int, category: Any = "cyber", **more: Any) -> str:
    details = {"type": "refusal", "category": category, "explanation": SECRET}
    return said(n, "refusal", details=details, **more)


def prompt(text: Any = SECRET, **more: Any) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}, **more})


RESULT = prompt([{"type": "tool_result", "tool_use_id": "x", "content": SECRET}])
ONE = {"at": T.format(1), "model": "claude-opus-5-6", "kind": "cyber"}


@pytest.mark.parametrize(
    ("lines", "idle", "want"),
    [
        ([prompt(), refusal(1)], True, [ONE]),
        ([prompt(), refusal(1)], False, []),  # at work: another Claude model may be answering now
        ([prompt(), refusal(1), prompt()], False, [ONE]),  # the next prompt came: that turn is over
        ([prompt(), refusal(1), said(2)], True, []),  # answered in the same turn by another model
        ([prompt(), refusal(1), RESULT], False, []),  # a tool's result is no new prompt
        ([prompt(), refusal(1), prompt(isMeta=True)], False, []),  # nor is Claude Code's own line
        ([prompt(), refusal(1, isSidechain=True)], True, []),  # a helper's
        ([prompt(), said(1)], True, []),  # it may say "I can't help with that": words are not read
        ([prompt("stop_reason refusal"), said(1)], True, []),
        (["{cut", refusal(1)], True, [ONE]),
        ([refusal(1, None)], True, [{**ONE, "kind": "not_said"}]),
        ([refusal(1, SECRET)], True, [{**ONE, "kind": "other"}]),
        ([refusal(1, {"x": SECRET})], True, [{**ONE, "kind": "other"}]),
        ([said(0), refusal(1, model="<synthetic>")], True, [ONE]),  # the model that spoke before
        ([refusal(1, model=SECRET)], True, [{**ONE, "model": "unknown"}]),
        ([refusal(1, timestamp=SECRET)], True, []),
        # refused, asked again, refused again: the worst kind of the turn, at the time of the last
        ([prompt(), refusal(0, "general_harms"), refusal(1)], True, [{**ONE, "kind": "general_harms"}]),
        ([prompt(), refusal(0, "general_harms"), refusal(1, None)], True, [{**ONE, "kind": "general_harms"}]),
        ([prompt(), refusal(0, "bio"), refusal(1)], True, [{**ONE, "kind": "bio"}]),
        ([prompt(), refusal(0, None), refusal(1)], True, [{**ONE, "kind": "not_said"}]),
        ([prompt(), refusal(0, "new"), refusal(1)], True, [{**ONE, "kind": "other"}]),
        ([prompt(), refusal(0), refusal(1, "general_harms")], True, [{**ONE, "kind": "general_harms"}]),
        ([prompt(), refusal(0, "bio"), said(0), RESULT, refusal(1)], True, [{**ONE, "kind": "bio"}]),
        ([prompt(), refusal(0, "bio"), prompt(isCompactSummary=True), refusal(1)], True, [{**ONE, "kind": "bio"}]),
        ([prompt(), refusal(0, "bio"), said(0), prompt(), refusal(1)], True, [ONE]),  # another turn
        # the next turn went well, or only reached an error
        ([prompt(), refusal(1), prompt(), said(2)], True, [{**ONE, "over": True}]),
        ([prompt(), refusal(1), prompt(), said(2, error="rate_limit")], True, [ONE]),
    ],
)  # fmt: skip
def test_which_turns_ended_as_a_refusal(lines, idle, want, tmp_path):
    got = refusals.ended(lines, idle)
    assert got == want and SECRET not in json.dumps(got)
    f = tmp_path / "t.jsonl"
    f.write_text("\n".join(lines) + "\n")
    assert refusals.of(f, idle) == want


def test_several_turns_and_a_file_that_is_not_there(tmp_path):
    lines = [x for n in range(1, 8) for x in (refusal(n), prompt())]
    assert [r["at"] for r in refusals.ended(lines, True)] == [T.format(n) for n in range(1, 8)]
    assert refusals.of(None, True) == [] == refusals.of(tmp_path / "gone", True)


def test_a_turn_longer_than_the_tail_is_read_from_its_beginning(tmp_path, monkeypatch):
    f = tmp_path / "t.jsonl"
    long = [prompt(), refusal(0, "general_harms"), *[said(0)] * 50, refusal(1)]
    f.write_text("\n".join(long) + "\n")
    monkeypatch.setattr(refusals, "TAIL_BYTES", 2000)
    assert refusals.of(f, True) == [{**ONE, "kind": "general_harms"}]
    monkeypatch.setattr(refusals, "WHOLE_BYTES", 3000)  # its beginning is out of reach: not known
    f.write_text("\n".join([*long, ""]) + "\n")
    assert refusals.of(f, True) == [{**ONE, "kind": "other"}]


def test_the_host_looks_only_when_the_hub_says_so_and_sends_no_words(tmp_path, monkeypatch):
    rig = IdRig(tmp_path)
    tr = tmp_path / "t.jsonl"
    tr.write_text(prompt() + "\n" + refusal(1) + "\n")
    looked: list[str] = []
    monkeypatch.setattr(
        rig.sup, "_member_transcript", lambda spec, agent: looked.append(agent) or tr
    )
    spec: Any = SimpleNamespace(slug="agent-hub", members=[], policies=Policies())
    answer: dict[str, Any] = {}
    plain = rig.hub.member_state

    def member_state(team, host, members, pause=None):
        plain(team, host, members, pause)
        return answer

    monkeypatch.setattr(rig.hub, "member_state", member_state)

    def report() -> dict[str, Any]:
        rig.now += 400
        facts = [
            {"agent_id": a, "state": s, "ctx_pct": None}
            for a, s in ((E1, "idle"), (E2, "compacting"), (LEAD, "down"))
        ]
        rig.sup._report(spec, rig.now, "running", facts)
        return {a: f.get("refusals") for a, f in rig.last_report().items()}

    assert set(report().values()) == {None} and looked == []
    answer["refusal_route"] = True
    report()  # this answer switches it on
    assert report() == {E1: [ONE], E2: None, LEAD: None}
    assert SECRET not in json.dumps(rig.hub.states[-1][2])
    answer.clear()
    report()
    assert set(report().values()) == {None}  # and off again
