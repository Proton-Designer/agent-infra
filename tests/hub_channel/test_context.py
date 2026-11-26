"""TASK-194: hub_channel reports this session's OWN context use: tail of its own transcript, the shared window table, unknown stays unknown."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from hub_channel import context as ctx
from hub_channel.config import Settings


def transcript(
    cfg: Path, sid: str, model: str, tokens: int, project: str = "-work-proj", pad: int = 0
) -> Path:
    d = cfg / "projects" / project
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{sid}.jsonl"
    filler = json.dumps({"type": "user", "message": {"content": "x" * 900}})
    last = json.dumps(
        {
            "type": "assistant",
            "message": {
                "model": model,
                "usage": {
                    "input_tokens": 3,
                    "cache_creation_input_tokens": 7,
                    "cache_read_input_tokens": tokens,
                },
            },
        }
    )
    p.write_text("\n".join([filler] * pad + [last]) + "\n")
    return p


def settings(tmp: Path, sid: str = "sid-1", **kw) -> Settings:
    return Settings(session_id=sid, session_dir=tmp / "state", claude_pid=4242, **kw)


def test_pct_is_tokens_over_the_real_window_and_numbers_only(tmp_path):
    transcript(tmp_path, "sid-1", "claude-sonnet-5-5", 560_000 - 10)
    r = ctx.measure(settings(tmp_path), tmp_path)
    assert (
        r["ctx_pct"] == 56.0
        and r["window"] == 1_000_000
        and r["tokens"] == 560_000
        and r["model"] == "claude-sonnet-5-5"
        and r["reason"] == ""
    )
    assert set(r) == {
        "ctx_pct",
        "tokens",
        "window",
        "model",
        "reason",
    }  # no transcript text can ride along
    transcript(tmp_path, "sid-2", "claude-haiku-4-5", 100_000)
    assert (
        ctx.measure(settings(tmp_path, "sid-2"), tmp_path)["ctx_pct"] == 50.0
    )  # a 200k model is judged against 200k, not 1M


def test_unknown_stays_unknown_never_zero_never_a_guess(tmp_path):
    assert ctx.measure(settings(tmp_path, ""), tmp_path) == {
        "ctx_pct": None,
        "reason": "no session id yet",
    }
    assert ctx.measure(settings(tmp_path, "nope"), tmp_path)["reason"] == "no transcript yet"
    transcript(tmp_path, "mystery", "some-new-model", 147_000)
    r = ctx.measure(settings(tmp_path, "mystery"), tmp_path)
    assert r["ctx_pct"] is None and r["tokens"] == 147_010 and "unknown" in r["reason"]
    d = tmp_path / "projects" / "p"
    d.mkdir(parents=True, exist_ok=True)
    (d / "empty.jsonl").write_text("")
    assert (
        ctx.measure(settings(tmp_path, "empty"), tmp_path)["reason"]
        == "no usage in the transcript yet"
    )


def test_a_big_transcript_is_read_from_the_tail_only(tmp_path):
    p = transcript(
        tmp_path, "big", "claude-sonnet-5-5", 250_000, pad=1500
    )  # ~1.4 MB of filler before the last usage line
    assert p.stat().st_size > ctx.TAIL_BYTES[0]
    assert ctx.measure(settings(tmp_path, "big"), tmp_path)["ctx_pct"] == 25.0
    # the usage line is far from the end: widen the window instead of reporting unknown
    with p.open("a") as f:
        f.write(
            "\n".join(
                json.dumps({"type": "user", "message": {"content": "y" * 900}}) for _ in range(600)
            )
            + "\n"
        )
    assert ctx.measure(settings(tmp_path, "big"), tmp_path)["ctx_pct"] == 25.0


def test_the_session_id_follows_a_clear_through_the_hooks_pid_record(tmp_path):
    transcript(tmp_path, "old-sid", "claude-sonnet-5-5", 100_000)
    transcript(tmp_path, "new-sid", "claude-sonnet-5-5", 20_000)
    s = settings(tmp_path, "old-sid")
    (tmp_path / "state").mkdir()
    assert ctx.measure(s, tmp_path)["ctx_pct"] == 10.0
    (tmp_path / "state" / "pid-4242.json").write_text(
        json.dumps({"agent_id": "cc-x", "session_id": "new-sid"})
    )  # the hook after /clear
    assert ctx.measure(s, tmp_path)["ctx_pct"] == 2.0


class FakeLink:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def put_context(self, body):
        self.sent.append(body)


def test_the_reporter_sends_on_change_and_at_least_every_minute_and_survives_a_dead_hub(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    transcript(tmp_path, "sid-1", "claude-sonnet-5-5", 100_000)
    link = FakeLink()
    r = ctx.ContextReporter(link, settings(tmp_path), 30)

    async def go():
        assert await r.tick(0.0) is True
        assert await r.tick(10.0) is False  # unchanged, young: nothing sent
        assert await r.tick(61.0) is True  # unchanged but old: the heartbeat
        transcript(tmp_path, "sid-1", "claude-sonnet-5-5", 300_000)
        assert await r.tick(70.0) is True  # changed
        assert [b["ctx_pct"] for b in link.sent] == [10.0, 10.0, 30.0]

        class Dead(FakeLink):
            async def put_context(self, body):
                raise RuntimeError("hub down")

        r2 = ctx.ContextReporter(Dead(), settings(tmp_path), 0.01)
        t = asyncio.create_task(r2.run())
        await asyncio.sleep(0.05)
        assert not t.done()  # a dead hub never stops the loop
        t.cancel()

    asyncio.run(go())
    off = ctx.ContextReporter(link, settings(tmp_path, ctx_interval_s=0))
    asyncio.run(off.run())  # 0 = off: returns at once


def test_a_synthetic_last_line_keeps_the_previous_real_number(tmp_path):
    p = transcript(tmp_path, "sid-1", "claude-sonnet-5-5", 300_000)
    with p.open("a") as f:
        f.write(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "model": "<synthetic>",
                        "usage": {"input_tokens": 0, "cache_read_input_tokens": 0},
                    },
                }
            )
            + "\n"
        )
    r = ctx.measure(settings(tmp_path), tmp_path)
    assert r["ctx_pct"] == 30.0 and r["model"] == "claude-sonnet-5-5"


def test_an_unchanged_transcript_is_not_read_again_and_a_change_or_a_new_session_is(
    tmp_path, monkeypatch
):
    p = transcript(tmp_path, "sid-1", "claude-sonnet-5-5", 100_000)
    reads = []
    real = ctx._tail_lines
    monkeypatch.setattr(ctx, "_tail_lines", lambda path, n: (reads.append(n), real(path, n))[1])
    memo: dict = {}
    s = settings(tmp_path)
    assert ctx.measure(s, tmp_path, memo)["ctx_pct"] == 10.0 and len(reads) == 1
    assert (
        ctx.measure(s, tmp_path, memo)["ctx_pct"] == 10.0 and len(reads) == 1
    )  # same path, mtime and size: served from the memo
    with p.open("a") as f:  # the transcript grew
        f.write(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "model": "claude-sonnet-5-5",
                        "usage": {"input_tokens": 3, "cache_read_input_tokens": 400_000},
                    },
                }
            )
            + "\n"
        )
    assert ctx.measure(s, tmp_path, memo)["ctx_pct"] == 40.0 and len(reads) == 2
    transcript(tmp_path, "sid-2", "claude-sonnet-5-5", 20_000)
    assert (
        ctx.measure(settings(tmp_path, "sid-2"), tmp_path, memo)["ctx_pct"] == 2.0
        and len(reads) == 3
    )  # another session id: not the old answer
    # the returned dict is a copy: a caller cannot corrupt the memo
    a = ctx.measure(settings(tmp_path, "sid-2"), tmp_path, memo)
    a["ctx_pct"] = 99
    assert ctx.measure(settings(tmp_path, "sid-2"), tmp_path, memo)["ctx_pct"] == 2.0


def test_a_missing_hub_teams_package_is_logged_once_at_warning_and_reports_unknown_with_the_reason(
    tmp_path, monkeypatch, caplog
):
    import logging
    import sys

    monkeypatch.setitem(
        sys.modules, "hub_teams", None
    )  # `from hub_teams import policies` now raises ImportError
    monkeypatch.setattr(ctx, "_import_warned", False)
    with caplog.at_level(logging.INFO, logger="hub_channel.context"):
        a = ctx.measure(settings(tmp_path), tmp_path)
        b = ctx.measure(settings(tmp_path), tmp_path)
    assert a["ctx_pct"] is None and "hub_teams missing" in a["reason"] and a == b
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1 and "hub_teams" in warns[0].getMessage()
