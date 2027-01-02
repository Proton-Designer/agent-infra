"""The periodic exposure check (review S2): a failing `tailscale-expose.sh check` reaches #ops once,
repeats at most daily, and says when it recovered; the text names nothing."""

from __future__ import annotations

import json

from hub.console.service import needs_you, status_bar
from hub.public.exposure import FAILED_TEXT, ExposureWatch, run_script
from tests.console.test_console import fake_probe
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


async def _green() -> bool:
    return True


async def _red() -> bool:
    return False


async def test_after_a_restart_the_next_green_check_says_recovered_once(hub):
    await ExposureWatch(hub.db, _red).tick()  # said before the restart
    restarted = ExposureWatch(hub.db, _green)
    await restarted.tick()
    await restarted.tick()
    await ExposureWatch(hub.db, _green).tick()  # and after the next restart nothing is left to say
    said = [json.loads(r["data"])["alert"] for r in await hub.db.fetchall(OPS)]
    assert said == ["public_exposure_failed", "public_exposure_recovered"]


async def test_an_old_failure_counts_only_until_the_watch_has_looked(hub):
    await ExposureWatch(hub.db, _red).tick()
    hub.app.state.settings.public_enabled = True
    hub.app.state.console_probe = fake_probe()
    hub.app.state.exposure_watch = watch = ExposureWatch(hub.db, _green)

    async def shown() -> str:
        bar = await status_bar(hub.db, hub.app.state, "ayman")
        return next(i["text"] for i in bar["items"] if i["key"] == "exposure")

    assert await shown() == "FAILING"  # no check since the start: the last word stands

    async def listed() -> bool:
        return any(
            FAILED_TEXT[:30] in i["text"] for i in await needs_you(hub.db, hub.app.state, "ayman")
        )

    assert await listed()
    watch.last_ok = True  # a check that was green, whatever the room still says
    assert await shown() == "\u2713" and not await listed()
    watch.last_ok = False
    assert await shown() == "FAILING"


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
        return SimpleNamespace(
            state=SimpleNamespace(settings=Settings(**kw), db=hub.db, notifier=None)
        )

    assert start_exposure_watch(app(public_enabled=False)) is None
    assert start_exposure_watch(app(public_enabled=True, exposure_check_interval_s=0)) is None
    task = start_exposure_watch(app(public_enabled=True, exposure_check_interval_s=3600))
    assert task is not None  # positive control
    task.cancel()
    with contextlib.suppress(BaseException):
        await task


async def test_the_alert_is_published_to_the_notifier_after_the_insert(hub):
    """Review F1: the wake dispatcher's ntfy ping for #ops and the dashboard stream hang off
    notifier.publish; a bare INSERT would sit in the table until someone reads #ops."""

    class Spy:
        def __init__(self) -> None:
            self.events: list[tuple[str, int, list[str]]] = []

        async def publish(self, room_id, seq, recipient_ids):
            row = await hub.db.fetchone("SELECT body FROM messages WHERE seq=?", (seq,))
            assert row is not None  # published AFTER the commit: the row is already readable
            self.events.append((room_id, seq, recipient_ids))

    spy, results = Spy(), [False, True]

    async def runner() -> bool:
        return results.pop(0)

    w = ExposureWatch(hub.db, runner, notifier=spy)
    await w.tick()  # failed
    await w.tick()  # recovered
    rows = await hub.db.fetchall("SELECT seq FROM messages WHERE room_id='room-ops' ORDER BY seq")
    assert [e[1] for e in spy.events] == [r["seq"] for r in rows] and len(rows) == 2
    assert all(e[0] == "room-ops" and e[2] == [] for e in spy.events)

    class Broken:
        async def publish(self, *a):
            raise RuntimeError("push failed")

    w2 = ExposureWatch(hub.db, runner_false(), notifier=Broken())
    assert await w2.tick() is False  # a failing push never breaks the check; the row is there
    assert len(await hub.db.fetchall(OPS)) == 3


def runner_false():
    async def r() -> bool:
        return False

    return r
