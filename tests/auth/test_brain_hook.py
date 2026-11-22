import asyncio
import logging

import httpx
from typer.testing import CliRunner

from hub.agents import service
from hub.agents.brain_hook import BrainCacheClearer
from hub.auth import scopes as sc
from hub.cli import app as cli_app
from hub.delivery import reaper

SECRET = "ahk_brain_service_token_xyz"


def clearer(tmp_path, handler, *, token=SECRET) -> BrainCacheClearer:
    f = tmp_path / "brain-token"
    f.write_text(token + "\n")
    f.chmod(0o600)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return BrainCacheClearer("http://127.0.0.1:8710/", str(f), client)


async def test_clear_posts_with_the_service_token(tmp_path):
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"cleared": 3})

    c = clearer(tmp_path, handler)
    assert c.enabled and await c.clear() is True
    req = seen[0]
    assert req.method == "POST" and req.url.path == "/internal/cache/clear"
    assert req.headers["authorization"] == f"Bearer {SECRET}"


async def test_clear_is_off_without_config_and_never_raises(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    off = BrainCacheClearer("", "")
    assert not off.enabled and await off.clear() is False

    def boom(req):
        raise httpx.ConnectError("brain-mcp down")

    assert await clearer(tmp_path, boom).clear() is False
    assert await clearer(tmp_path, lambda r: httpx.Response(401, json={})).clear() is False
    assert await clearer(tmp_path, lambda r: httpx.Response(500)).clear() is False
    missing = BrainCacheClearer("http://x", str(tmp_path / "nope"), None)
    assert await missing.clear() is False
    assert SECRET not in "\n".join(r.getMessage() for r in caplog.records)  # never logged
    assert any("brain cache clear" in r.getMessage() for r in caplog.records)  # but it is logged


async def test_api_revoke_tells_brain_mcp_and_survives_its_failure(hub, tmp_path):
    calls = []

    def ok(req):
        calls.append(req)
        return httpx.Response(200, json={"cleared": 1})

    hub.app.state.brain_cache = clearer(tmp_path, ok)
    await hub.make("w1")
    r = await hub.client.delete("/v1/agents/w1", headers=hub.h(hub.admin))
    assert r.status_code == 200 and len(calls) == 1

    # brain-mcp unreachable: the revoke still succeeds
    def down(req):
        raise httpx.ConnectError("down")

    hub.app.state.brain_cache = clearer(tmp_path, down)
    await hub.make("w2")
    r = await hub.client.delete("/v1/agents/w2", headers=hub.h(hub.admin))
    assert r.status_code == 200 and r.json()["revoked"] == ["w2"]
    # a failed revoke (unknown agent) does not clear anything
    n = len(calls)
    hub.app.state.brain_cache = clearer(tmp_path, ok)
    assert (
        await hub.client.delete("/v1/agents/ghost", headers=hub.h(hub.admin))
    ).status_code == 404
    assert len(calls) == n


async def test_reaper_pass_that_expires_agents_clears_once(hub):
    calls = []

    async def on_revoked():
        calls.append(1)

    sess = await service.spawn_session(
        hub.db, "ayman", frozenset(sc.ALL_SCOPES), machine="m", project="p"
    )
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE agents SET expires_at='2000-01-01T00:00:00.000Z' WHERE id=?", (sess.id,)
        )
    task = asyncio.create_task(
        reaper.run_forever(hub.db, hub.app.state.notifier, hub.app.state.presence, 0.01, on_revoked)
    )
    for _ in range(100):
        if calls:
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.1)  # further (empty) passes must not call again
    task.cancel()
    assert calls == [1]


def test_cli_revoke_and_rotate_clear_the_brain_cache(tmp_path, monkeypatch):
    db = str(tmp_path / "hub.db")
    runner = CliRunner()
    runner.invoke(cli_app, ["init", "--db", db])
    runner.invoke(cli_app, ["agent", "create", "w1", "--kind", "sdk_worker", "--db", db])
    cleared = []
    monkeypatch.setattr(BrainCacheClearer, "clear_sync", lambda self: cleared.append(1) or True)
    assert runner.invoke(cli_app, ["token", "rotate", "w1", "--db", db]).exit_code == 0
    assert runner.invoke(cli_app, ["agent", "revoke", "w1", "--db", db]).exit_code == 0
    assert cleared == [1, 1]


async def test_clear_refuses_a_world_readable_token_file(tmp_path):
    called = []
    c = clearer(tmp_path, lambda r: called.append(r) or httpx.Response(200, json={}))
    (tmp_path / "brain-token").chmod(0o644)
    assert await c.clear() is False and called == []


async def test_clear_refuses_a_symlinked_foreign_empty_or_non_regular_token_file(tmp_path, caplog):
    import os

    called = []
    real = tmp_path / "brain-token"
    c = clearer(tmp_path, lambda r: called.append(r) or httpx.Response(200, json={}))
    link = tmp_path / "link"
    link.symlink_to(real)
    c.token_file = link  # O_NOFOLLOW: a symlink is refused even to a good 0600 file
    assert await c.clear() is False and called == []
    c.token_file = tmp_path  # a directory
    assert await c.clear() is False and called == []
    empty = tmp_path / "empty"
    empty.write_text("")
    os.chmod(empty, 0o600)
    c.token_file = empty
    assert await c.clear() is False and called == []
    c.token_file = real  # and the good file still works
    assert await c.clear() is True and len(called) == 1
    assert str(tmp_path) not in caplog.text  # refusals never log the path


def test_read_secret_file_rules(tmp_path):
    import os

    import pytest

    from hub.auth.secretfile import SecretFileError, read_secret_file

    f = tmp_path / "s"
    f.write_text("  tok  \n")
    os.chmod(f, 0o600)
    assert read_secret_file(f) == "tok"
    for mode in (0o644, 0o640, 0o604):
        os.chmod(f, mode)
        with pytest.raises(SecretFileError, match="readable by others"):
            read_secret_file(f)
    os.chmod(f, 0o600)
    for bad in (tmp_path / "nope", tmp_path):
        with pytest.raises(SecretFileError):
            read_secret_file(bad)
    big = tmp_path / "big"
    big.write_text("x" * 20000)
    os.chmod(big, 0o600)
    with pytest.raises(SecretFileError, match="too large"):
        read_secret_file(big)
