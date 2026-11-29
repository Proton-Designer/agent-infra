"""NOTICE-NOISE-2: a pushed block says a thing once. The replay below is the shape of what filled the lead's session: a card whose
data repeated its text, review notices, and a block notice."""

from __future__ import annotations

import pytest

from hub_channel import compact
from hub_channel.push import UPDATE_CHARS, build_event, compact_text, lean

TITLE = "Test flake: done today fails across local midnight"
SPEC = "Find the root cause and fix it. " * 12


def msg(kind="text", content="hi", data=None, **more):
    return {
        "id": "01M8JYKSEKTBZR6KN8R080QNDB",
        "seq": 7,
        "room": "team-x",
        "from": {"id": "agent-hub-eng3"},
        "sent_at": "2026-11-29T06:06:55Z",
        "kind": kind,
        "trust": "untrusted_peer_content",
        "content": content,
        "data": data,
        "thread_root": None,
        **more,
    }


CARD = msg("task", f"{TITLE}\n\n{SPEC}", {"task": {"title": TITLE, "spec": SPEC, "inputs": []}})
REVIEW = msg(
    "task_update",
    "task review: eng3-midnight @979e4c55; eng1 reviews. " + "Detail. " * 60 + "\nmore lines",
    thread_root="01M8JYKSEKTBZR6KN8R080QNDA",
)
BLOCK = msg(
    "text",
    "Blocked: 'x' (T) is blocked on you. why (task 01M8JZ3Y9HD5DMDVTGBH6H2Y35)",
    {"kind": "task_blocked", "task_id": "01M8JZ3Y9HD5DMDVTGBH6H2Y35", "team_id": "t"},
)


@pytest.mark.parametrize("compact_on", [False, True])
def test_a_card_is_not_said_twice_and_a_review_is_one_short_line(compact_on):
    if compact_on and compact.renderer() is None:
        pytest.skip("no hub sources")
    card, _ = build_event(CARD, compact_on, "lead")
    assert card.count(SPEC.strip()) == 1 and '"spec"' not in card
    review, _ = build_event(REVIEW, compact_on, "lead")
    assert "task review: eng3-midnight @979e4c55" in review and "get_message(" in review
    assert "more lines" not in review and len(review) < UPDATE_CHARS + 260
    assert "task_blocked" not in build_event(BLOCK, compact_on, "lead")[0]


def test_the_short_update_names_its_card_and_stays_quoted():
    block = compact_text(lean(REVIEW))
    head, body = block.split("\n")
    assert f"re {REVIEW['thread_root']} · msg {REVIEW['id']}" in head
    assert body.startswith("| task review")
    short = msg("task_update", "task failed: no disk")
    assert compact_text(lean(short)).endswith("| task failed: no disk")


def test_ayman_and_data_that_says_more_are_left_alone():
    his = {**REVIEW, "trust": "owner_verified"}
    assert lean(his) is his
    extra = {**CARD, "data": {"task": {"title": TITLE, "spec": "something else", "inputs": []}}}
    assert "something else" in build_event(extra)[0]
    jarvis = msg("text", "run it", {"kind": "jarvis_task", "task_id": "t1"})
    assert lean(jarvis) is jarvis


def test_replay_pushes_are_much_smaller():
    batch = [CARD, REVIEW, BLOCK]
    before = sum(len(compact_text(e)) for e in batch)
    after = sum(len(build_event(e)[0]) for e in batch)
    assert after < before * 0.6, (before, after)
