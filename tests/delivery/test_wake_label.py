"""DUET-LABEL-RING: the github_comment wake's optional first-ring label. Off by default; a new message's ring removes and adds
the label, retries stay comments, and a label call that fails falls back to the comment for that ring. GitHub is mocked."""

import json

import httpx
import pytest

from hub.delivery.wake import validate_wake
from tests.delivery.test_wake import SECRET, rig  # noqa: F401  (rig is a fixture)

FIRST = {"pr": 3, "label": "ring-duet"}
TARGET = {"repo": "ayman/duet-doorbell", "pr": 1, "name": "Duet", "first_ring_label": FIRST}
BASE = "/repos/ayman/duet-doorbell/issues"
REMOVE = ("DELETE", f"{BASE}/3/labels/ring-duet")
ADD = ("POST", f"{BASE}/3/labels")
COMMENT = ("POST", f"{BASE}/1/comments")


@pytest.fixture
def gh(rig):  # noqa: F811
    calls: list[httpx.Request] = []
    status: dict[tuple[str, str], int | str] = {}

    def handler(req):
        calls.append(req)
        got = status.get((req.method, req.url.path), 200)
        if got == "timeout":
            raise httpx.ReadTimeout("slow", request=req)
        return httpx.Response(int(got), json={})

    rig.d._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rig.d._gh_token = lambda: "gh-cli-token"
    rig.calls, rig.status = calls, status
    return rig


def made(gh) -> list[tuple[str, str]]:
    return [(r.method, r.url.path) for r in gh.calls]


async def duet(gh, mode: str | None = "on") -> str:
    target = TARGET if mode is None else {**TARGET, "label_mode": mode}
    await gh.agent(
        "duet", {"type": "github_comment", "target": target, "min_interval_s": 60}, tier="public"
    )
    return await gh.dm("sender", "duet")


async def test_the_first_ring_removes_and_adds_the_label_and_carries_no_content(gh):
    await gh.say("sender", await duet(gh))
    assert made(gh) == [REMOVE, ADD]
    assert json.loads(gh.calls[1].content) == {"labels": ["ring-duet"]} and not gh.calls[0].content
    assert all(SECRET not in r.content.decode() + str(r.url) for r in gh.calls)
    (row,) = await gh.log("duet")
    assert (row["type"], row["ok"], row["reason"]) == ("github_comment", 1, "label")


async def test_a_label_that_was_not_there_is_fine(gh):
    gh.status[REMOVE] = 404
    await gh.say("sender", await duet(gh))
    assert made(gh) == [REMOVE, ADD]


@pytest.mark.parametrize("mode", [None, "off"])
async def test_off_is_the_default_and_posts_only_the_comment(gh, mode):
    await gh.say("sender", await duet(gh, mode))
    assert made(gh) == [COMMENT]


async def test_the_retry_of_the_same_message_is_the_comment(gh):
    await gh.say("sender", await duet(gh))
    gh.clock.advance(gh.d.retry_schedule[0] + 1)
    await gh.d.tick()
    assert made(gh) == [REMOVE, ADD, COMMENT]
    assert "retry" in json.loads(gh.calls[2].content)["body"]


@pytest.mark.parametrize(
    "call,got,error",
    [
        (REMOVE, 500, "http_500"),
        (REMOVE, "timeout", "http_error"),
        (ADD, 403, "http_403"),
        (ADD, 404, "http_404"),
        (ADD, "timeout", "http_error"),
    ],
)
async def test_a_label_failure_posts_the_comment_at_once_and_is_logged(gh, call, got, error):
    gh.status[call] = got
    await gh.say("sender", await duet(gh))
    assert made(gh)[-1] == COMMENT and made(gh).count(COMMENT) == 1
    if call == REMOVE:
        assert ADD not in made(gh)
    rang, failed = sorted(await gh.log("duet"), key=lambda r: r["type"])  # same instant: by type
    assert (failed["type"], failed["ok"], failed["error"]) == ("suppressed", 0, error)
    assert (rang["type"], rang["ok"]) == ("github_comment", 1)
    assert len(await gh.d._recent_wakes("duet")) == 1  # the failed try costs nothing of the cap


async def test_the_floor_between_rings_holds_for_labels(gh):
    room = await duet(gh)
    await gh.say("sender", room)
    gh.clock.advance(30)
    await gh.say("sender", room)
    assert made(gh) == [REMOVE, ADD]
    gh.clock.advance(31)
    await gh.d.tick()
    assert made(gh) == [REMOVE, ADD, REMOVE, ADD]


async def test_a_label_ring_counts_toward_the_hourly_cap(gh):
    gh.d.max_per_hour = 1
    room = await duet(gh)
    await gh.say("sender", room)
    gh.clock.advance(120)
    await gh.say("sender", room)
    assert made(gh) == [REMOVE, ADD]
    assert (await gh.log("duet"))[-1]["error"] == "cap_reached"


@pytest.mark.parametrize(
    "extra",
    [
        {"label_mode": "on", "first_ring_label": None},
        {"label_mode": "yes"},
        {"first_ring_label": {"pr": 0, "label": "x"}},
        {"first_ring_label": {"pr": True, "label": "x"}},
        {"first_ring_label": {"pr": 3}},
        {"first_ring_label": {"pr": 3, "label": "a/b"}},
        {"first_ring_label": {"pr": 3, "label": ""}},
        {"first_ring_label": {"pr": 3, "label": "x", "repo": "o/r"}},
        {"first_ring_label": "ring-duet"},
    ],
)
def test_a_bad_label_target_is_refused(extra):
    target = {"repo": "o/r", "pr": 1, **extra}
    if target.get("first_ring_label") is None:
        target.pop("first_ring_label", None)
    with pytest.raises(ValueError):
        validate_wake({"type": "github_comment", "target": target})


def test_a_good_label_target_is_kept_as_given():
    target = {**TARGET, "label_mode": "off"}
    assert validate_wake({"type": "github_comment", "target": target})["target"] == target
