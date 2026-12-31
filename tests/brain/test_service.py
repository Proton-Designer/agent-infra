import json
import os

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, ValidationError
from typer.testing import CliRunner

from brain.cli import app
from brain.config import BrainSettings
from brain.drive import AuthExpired, DriveError, FakeDrive
from brain.events import HubEvents
from brain.indexer import Health, Indexer, IndexerError
from brain.service import build, create_health_app
from brain.state import IndexerState
from tests.brain.fakes import FakeGraph


async def test_healthz_is_200_when_fresh_503_when_stale():
    t = {"now": 0.0}
    health = Health(clock=lambda: t["now"])
    async with AsyncClient(
        transport=ASGITransport(app=create_health_app(health)), base_url="http://t"
    ) as c:
        r = await c.get("/healthz")
        assert r.status_code == 503 and r.json()["healthy"] is False  # no successful poll yet
        health.ok_now()
        r = await c.get("/healthz")
        assert r.status_code == 200 and r.json()["healthy"] is True
        t["now"] += 301
        r = await c.get("/healthz")
        assert r.status_code == 503 and r.json()["seconds_since_success"] == 301.0
        health.failed("AuthExpired: re-run brain auth")
        assert (await c.get("/healthz")).json()["last_error"].startswith("AuthExpired")
        assert (await c.get("/docs")).status_code == 404  # nothing but /healthz is exposed


def test_settings_validation(monkeypatch):
    assert BrainSettings().healthz_host == "127.0.0.1" and BrainSettings().healthz_port == 8711
    for host in ("0.0.0.0", "192.168.1.5", "mini.local"):
        with pytest.raises(ValidationError):
            BrainSettings(healthz_host=host)
    for bad in (0, 1, 601):
        with pytest.raises(ValidationError):
            BrainSettings(poll_interval_s=bad)
    assert BrainSettings(poll_interval_s=30).poll_interval_s == 30
    s = BrainSettings()
    assert s.oauth_client_json.endswith("/.config/agent-infra/google-oauth-client.json")
    assert not s.oauth_client_json.startswith("~")
    monkeypatch.setenv("BRAIN_ROOT_FOLDER_ID", "abc")
    assert BrainSettings().root_folder_id == "abc"


def test_neo4j_password_from_a_secret_file(tmp_path):
    p = tmp_path / "pw"
    p.write_text("s3cret\n")
    assert BrainSettings(neo4j_password_file=str(p)).neo4j_secret() == "s3cret"
    assert BrainSettings(neo4j_password=SecretStr("x")).neo4j_secret() == "x"


async def test_build_needs_a_root_folder_and_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_TOKEN_FILE", str(tmp_path / "none.json"))
    with pytest.raises(IndexerError, match="BRAIN_ROOT_FOLDER_ID"):
        await build(BrainSettings(root_folder_id=""))
    with pytest.raises(IndexerError, match="brain auth"):
        await build(BrainSettings(root_folder_id="abc", token_file=str(tmp_path / "none.json")))


# ---------------------------------------------------------------- hub events
async def test_hub_events_post_counts_only(tmp_path):
    tok = tmp_path / "tok"
    tok.write_text("ahk_token\n")
    os.chmod(tok, 0o600)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ev = HubEvents("http://hub:8700/", str(tok), client)
    await ev.batch_summary(3, 2, 1)
    await ev.batch_summary(0, 0, 0)  # nothing happened: nothing posted
    await ev.batch_summary(0, 5, 0)
    assert len(seen) == 2
    req = seen[0]
    assert req.url.raw_path == b"/v1/brain/changes"
    assert req.headers["authorization"] == "Bearer ahk_token"
    assert json.loads(req.read()) == {"created": 3, "updated": 2, "deleted": 1}
    assert json.loads(seen[1].read()) == {"created": 0, "updated": 5, "deleted": 0}
    await ev.close()


async def test_a_personal_health_note_produces_no_identifying_text_on_the_hub(tmp_path):
    """What goes to the hub is numbers: it must not name the note, its path, its area, its drive id or its author."""
    tok = tmp_path / "tok"
    tok.write_text("ahk_token\n")
    os.chmod(tok, 0o600)
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.url.raw_path.decode() + " " + request.read().decode())
        return httpx.Response(201, json={})

    drive = FakeDrive()
    root = drive.add_folder("Brain")
    personal = drive.add_folder("Personal", root)
    health = drive.add_folder("Health", personal)
    note_id = drive.add_file("Secret Plan.md", "---\nsummary: diagnosis details\n---\nbody", health)
    state = await IndexerState.open(":memory:")
    events = HubEvents(
        "http://hub", str(tok), httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    idx = Indexer(drive, FakeGraph(), state, root, events=events)
    await idx.bootstrap()
    drive.edit(note_id, "changed")
    await idx.poll_once()
    drive.trash(note_id)
    await idx.poll_once()
    assert len(bodies) == 3
    text = " ".join(bodies)
    for needle in (
        "Secret",
        "Plan",
        "Health",
        "Personal",
        "diagnosis",
        note_id,
        "Fake User",
        ".md",
        "/",
    ):
        if needle == "/":
            continue
        assert needle not in text.replace("/v1/brain/changes", ""), needle
    posted = [json.loads(b.split(" ", 1)[1]) for b in bodies]
    assert posted == [
        {"created": 1, "updated": 0, "deleted": 0},
        {"created": 0, "updated": 1, "deleted": 0},
        {"created": 0, "updated": 0, "deleted": 1},
    ]
    await events.close()
    await state.close()


async def test_hub_events_never_raise(tmp_path):
    def boom(request):
        raise httpx.ConnectError("down")

    ev = HubEvents(
        "http://hub",
        str(tmp_path / "missing-token"),
        httpx.AsyncClient(transport=httpx.MockTransport(boom)),
    )
    await ev.batch_summary(1, 0, 0)  # no token file, no hub: still silent
    tok = tmp_path / "tok"
    tok.write_text("t")
    os.chmod(tok, 0o600)
    ev2 = HubEvents("http://hub", str(tok), httpx.AsyncClient(transport=httpx.MockTransport(boom)))
    await ev2.batch_summary(1, 0, 0)
    refused = HubEvents(
        "http://hub",
        str(tok),
        httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403))),
    )
    await refused.batch_summary(1, 0, 0)


async def test_hub_events_refuse_a_world_readable_token_file(tmp_path, caplog):
    tok = tmp_path / "tok"
    tok.write_text("ahk_secret")
    os.chmod(tok, 0o644)
    called = []
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: called.append(r) or httpx.Response(201))
    )
    await HubEvents("http://hub", str(tok), client).batch_summary(1, 0, 0)
    assert called == []  # never sent
    assert "readable by others" in caplog.text and "ahk_secret" not in caplog.text


# ---------------------------------------------------------------- expired credentials in the loop
async def test_expired_credentials_turn_health_red_and_are_not_retried():
    class ExpiredDrive(FakeDrive):
        async def get_start_page_token(self):
            raise AuthExpired("invalid_grant")

    drive = ExpiredDrive()
    root = drive.add_folder("Brain")
    state = await IndexerState.open(":memory:")
    slept = []

    async def sleep(d):
        slept.append(d)

    import asyncio

    stop = asyncio.Event()
    idx = Indexer(drive, FakeGraph(), state, root, sleep=sleep)

    async def stop_after_first(d):
        slept.append(d)
        stop.set()

    idx.sleep = stop_after_first
    await idx.run_forever(stop)
    assert idx.health.last_error and "AuthExpired" in idx.health.last_error
    assert not idx.health.healthy() and len(slept) == 1  # one poll interval, no retry storm
    assert isinstance(DriveError(401), Exception)
    await state.close()


# ---------------------------------------------------------------- CLI
def test_cli_status_and_auth_check_without_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_TOKEN_FILE", str(tmp_path / "none.json"))
    monkeypatch.setenv("BRAIN_STATE_PATH", str(tmp_path / "state.db"))
    r = CliRunner().invoke(app, ["status"])
    assert r.exit_code == 0 and '"credentials": "missing"' in r.output
    assert '"notes_indexed": 0' in r.output and '"root_folder_id_set": false' in r.output
    r = CliRunner().invoke(app, ["auth", "--check"])
    assert r.exit_code == 1 and "brain auth" in r.output


def test_cli_auth_without_client_json_explains_what_to_do(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_TOKEN_FILE", str(tmp_path / "t.json"))
    r = CliRunner().invoke(app, ["auth", "--client-json", str(tmp_path / "missing.json")])
    assert r.exit_code == 1 and "NU-3" in r.output


def test_cli_run_without_config_fails_clearly(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_TOKEN_FILE", str(tmp_path / "t.json"))
    monkeypatch.setenv("BRAIN_ROOT_FOLDER_ID", "")
    r = CliRunner().invoke(app, ["run"])
    assert r.exit_code == 1 and "BRAIN_ROOT_FOLDER_ID" in r.output


def test_change_counts_are_off_until_switched_on(monkeypatch):
    """They call a librarian pass by themselves, which uses the plan: such a thing ships off."""
    monkeypatch.delenv("BRAIN_REPORT_CHANGES", raising=False)
    assert BrainSettings(_env_file=None).report_changes is False  # type: ignore[call-arg]
    monkeypatch.setenv("BRAIN_REPORT_CHANGES", "1")
    assert BrainSettings(_env_file=None).report_changes is True  # type: ignore[call-arg]


async def test_change_counts_go_to_the_hub_and_are_kept_until_it_takes_them(tmp_path):
    """Item 15: the post to #brain-updates was always refused; the counts have their own route."""
    token = tmp_path / "token"
    token.write_text("t")
    token.chmod(0o600)
    sent: list[tuple[str, dict]] = []
    answers = [503, 200, 200]

    def hub(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, json.loads(request.content)))
        return httpx.Response(answers.pop(0))

    client = httpx.AsyncClient(transport=httpx.MockTransport(hub))
    events = HubEvents("http://127.0.0.1:8700", str(token), client)
    await events.batch_summary(1, 2, 0)  # refused
    await events.batch_summary(0, 1, 1)
    await events.batch_summary(1, 0, 0)
    assert [p for p, _ in sent] == ["/v1/brain/changes"] * 3
    assert [b for _, b in sent] == [
        {"created": 1, "updated": 2, "deleted": 0},
        {"created": 1, "updated": 3, "deleted": 1},
        {"created": 1, "updated": 0, "deleted": 0},
    ]
    off = HubEvents("http://127.0.0.1:8700", str(token), client, changes=False)
    await off.batch_summary(5, 5, 5)
    assert len(sent) == 3
