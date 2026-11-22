"""The periodic exposure check (review S2): a failing `tailscale-expose.sh check` reaches #ops once,
repeats at most daily, and says when it recovered; the text names nothing."""

from __future__ import annotations

import json

from hub.public.exposure import FAILED_TEXT, ExposureWatch, run_script
from tests.scripts.test_tailscale_expose import GOOD, Rig

OPS = "SELECT body, kind, sender_id, data FROM messages WHERE room_id='room-ops' ORDER BY seq"


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


async def test_failure_posts_once_repeats_daily_and_recovery_is_announced(hub):
    clock, results = Clock(), [False, False, False, False, True, True]

    async def runner() -> bool:
        return results.pop(0)

    w = ExposureWatch(hub.db, runner, clock, repeat_s=86400)
    assert await w.tick() is False
    assert await w.tick() is False  # still failing, same hour: no second message
    rows = await hub.db.fetchall(OPS)
    assert [r["body"] for r in rows] == [FAILED_TEXT] and rows[0]["kind"] == "system"
    assert rows[0]["sender_id"] == "system"
    assert json.loads(rows[0]["data"]) == {"alert": "public_exposure_failed"}
    clock.t += 86400 + 1  # a day later it is repeated once
    assert await w.tick() is False
    assert len(await hub.db.fetchall(OPS)) == 2
    assert await w.tick() is False  # (the fourth failing result, same instant: nothing new)
    assert len(await hub.db.fetchall(OPS)) == 2
    assert await w.tick() is True  # recovered: ONE message...
    assert await w.tick() is True  # ...and nothing after
    bodies = [r["body"] for r in await hub.db.fetchall(OPS)]
    assert len(bodies) == 3 and "recovered" in bodies[-1]


async def test_a_clean_run_posts_nothing_and_the_text_names_nothing(hub):
    async def ok() -> bool:
        return True

    w = ExposureWatch(hub.db, ok)
    assert await w.tick() is True
    assert await hub.db.fetchall(OPS) == []
    for word in ("ts.net", "443", "8443", "8720", "funnel"):
        assert word not in FAILED_TEXT.lower().replace("scripts/tailscale-expose.sh", "")


async def test_a_runner_that_raises_is_a_failed_check(hub):
    async def boom() -> bool:
        raise RuntimeError("x")

    assert await ExposureWatch(hub.db, boom).tick() is False
    assert len(await hub.db.fetchall(OPS)) == 1


async def test_the_real_script_is_run_and_its_verdict_decides(tmp_path):
    import json as _json

    rig = Rig(tmp_path)
    extra = {k: v for k, v in rig.env().items() if k.startswith(("FAKE_TS", "TAILSCALE"))}
    rig.put(GOOD)
    assert await run_script(extra_env=extra) is True
    bad = _json.loads(_json.dumps(GOOD))
    bad["AllowFunnel"]["mini.tail1234.ts.net:8443"] = True
    rig.put(bad)
    assert await run_script(extra_env=extra) is False  # positive control: a forbidden funnel fails
    assert await run_script(script=tmp_path / "missing.sh") is False  # cannot run: fail closed


async def test_the_watch_starts_only_for_an_enabled_public_endpoint_with_an_interval(hub):
    import contextlib
    from types import SimpleNamespace

    from hub.config import Settings
    from hub.public.exposure import start_exposure_watch

    def app(**kw):
        return SimpleNamespace(state=SimpleNamespace(settings=Settings(**kw), db=hub.db))

    assert start_exposure_watch(app(public_enabled=False)) is None
    assert start_exposure_watch(app(public_enabled=True, exposure_check_interval_s=0)) is None
    task = start_exposure_watch(app(public_enabled=True, exposure_check_interval_s=3600))
    assert task is not None  # positive control
    task.cancel()
    with contextlib.suppress(BaseException):
        await task
