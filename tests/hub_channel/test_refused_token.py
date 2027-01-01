"""A token the hub refused rests: the same one is asked with ever more rarely, a new one at once."""

from __future__ import annotations

import asyncio

import httpx2
import pytest

from hub_channel import link as lk


class Hub:
    """Answers every request with `status`, and counts them per token."""

    def __init__(self) -> None:
        self.status, self.asked = 401, []

    def http(self, headers: dict[str, str]) -> httpx2.AsyncClient:
        async def answer(request: httpx2.Request) -> httpx2.Response:
            self.asked.append(request.headers["authorization"].removeprefix("Bearer "))
            for _ in range(5):  # the others are on their way too before the first hears back
                await asyncio.sleep(0)
            return httpx2.Response(self.status, json={"messages": []})

        return httpx2.AsyncClient(headers=headers, transport=httpx2.MockTransport(answer))


class Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.t = 1000.0
        monkeypatch.setattr(lk.time, "monotonic", lambda: self.t)


@pytest.fixture
def rig(monkeypatch):
    hub, clock, token = Hub(), Clock(monkeypatch), ["old"]
    return hub, clock, token, lk.HubLink("http://hub/mcp", lambda: token[0], http_factory=hub.http)


async def refused(call) -> None:
    with pytest.raises(lk.HubUnavailable, match="refused"):
        await call


async def test_a_day_of_a_revoked_token_is_a_few_dozen_questions(rig):
    hub, clock, _, link = rig
    for _ in range(24 * 3600 // 30):  # the context report every 30 s, for a day
        await refused(link.put_context({}))
        clock.t += 30
    assert 24 <= len(hub.asked) <= 32  # was 2,880


async def test_a_new_token_is_asked_with_at_once_and_a_good_answer_ends_the_rest(rig):
    hub, clock, token, link = rig
    await refused(link.inbox(None, 0))
    await refused(link.pending())
    assert hub.asked == ["old"]
    token[0], hub.status = "new", 200
    await link.put_context({})
    assert hub.asked == ["old", "new"]
    token[0] = (
        "old"  # refused by mistake (the hub was restoring): half a minute later it works again
    )
    clock.t += lk.REFUSED_START_S + 1
    await link.put_context({})
    await link.put_context({})
    assert hub.asked == ["old", "new", "old", "old"]


async def test_questions_asked_at_the_same_moment_count_as_one_refusal(rig):
    hub, clock, _, link = rig
    got = await asyncio.gather(*(link.put_context({}) for _ in range(5)), return_exceptions=True)
    assert all(isinstance(e, lk.HubUnavailable) for e in got) and len(hub.asked) == 5
    clock.t += lk.REFUSED_START_S + 1
    await refused(link.put_context({}))
    assert len(hub.asked) == 6


@pytest.mark.parametrize("status", [403, 404, 500, 503])
async def test_no_other_answer_rests_the_token(rig, status):
    hub, _, _, link = rig
    hub.status = status
    for _ in range(3):
        with pytest.raises(lk.HubUnavailable):
            await link.put_context({})
    assert len(hub.asked) == 3


async def test_a_session_that_only_connects_rests_too(rig, monkeypatch):
    hub, clock, _, link = rig
    day = clock.t + 24 * 3600

    async def sleep(s: float) -> None:
        clock.t += s
        if clock.t >= day:
            link._stop.set()

    monkeypatch.setattr(link, "_sleep", sleep)
    await link._run()
    assert 24 <= len(hub.asked) <= 32  # was 2,884


async def test_the_connection_waits_too_and_says_why(rig, monkeypatch):
    hub, _, token, link = rig
    await refused(link.pending())
    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)
        if len(slept) == 3:
            link._stop.set()
        await asyncio.sleep(0)

    monkeypatch.setattr(link, "_sleep", sleep)
    await asyncio.wait_for(link._run(), 5)
    assert hub.asked == ["old"] and all(s <= lk.BACKOFF_CAP_S for s in slept)
    assert link.token_error == lk.REFUSED and token == ["old"]
