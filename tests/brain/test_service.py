import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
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
    assert BrainSettings(neo4j_password="x").neo4j_secret() == "x"


async def test_build_needs_a_root_folder_and_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_TOKEN_FILE", str(tmp_path / "none.json"))
    with pytest.raises(IndexerError, match="BRAIN_ROOT_FOLDER_ID"):
        await build(BrainSettings(root_folder_id=""))
    with pytest.raises(IndexerError, match="brain auth"):
        await build(BrainSettings(root_folder_id="abc", token_file=str(tmp_path / "none.json")))


# ---------------------------------------------------------------- hub events
async def test_hub_events_post_title_path_and_user_but_never_content(tmp_path):
    tok = tmp_path / "tok"
    tok.write_text("ahk_token\n")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ev = HubEvents("http://hub:8700/", str(tok), client)
    await ev.note_event("updated", "MyHomeBase", "Business/MyHomeBase.md", "Ayman")
    req = seen[0]
    assert req.url.raw_path == b"/v1/rooms/%23brain-updates/messages"
    assert req.headers["authorization"] == "Bearer ahk_token"
    body = req.read().decode()
    assert "note updated: MyHomeBase by Ayman" in body and "Business/MyHomeBase.md" in body
    await ev.close()


async def test_hub_events_never_raise(tmp_path):
    def boom(request):
        raise httpx.ConnectError("down")

    ev = HubEvents(
        "http://hub",
        str(tmp_path / "missing-token"),
        httpx.AsyncClient(transport=httpx.MockTransport(boom)),
    )
    await ev.note_event("created", "X", "X.md", None)  # no token file, no hub: still silent
    tok = tmp_path / "tok"
    tok.write_text("t")
    ev2 = HubEvents("http://hub", str(tok), httpx.AsyncClient(transport=httpx.MockTransport(boom)))
    await ev2.note_event("created", "X", "X.md", None)
    refused = HubEvents(
        "http://hub",
        str(tok),
        httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403))),
    )
    await refused.note_event("created", "X", "X.md", None)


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
