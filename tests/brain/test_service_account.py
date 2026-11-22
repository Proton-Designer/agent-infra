"""Service-account credentials for Drive: a fake key file only, nothing here calls Google."""

import json
import os
import stat

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from typer.testing import CliRunner

import brain.cli as cli
from brain import auth as brain_auth
from brain.auth import AuthError, FileStore, load_service_account, resolve_credentials
from brain.config import BrainSettings
from brain.drive import SCOPES

EMAIL = "indexer@proj-123.iam.gserviceaccount.com"


def make_key(**over):
    pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )
    info = {"type": "service_account", "project_id": "proj-123", "private_key_id": "k1", "private_key": pem,
            "client_email": EMAIL, "client_id": "1", "token_uri": "https://oauth2.googleapis.com/token"}  # fmt: skip
    info.update(over)
    return info


def write(path, info, mode=0o600):
    path.write_text(json.dumps(info) if not isinstance(info, str) else info)
    os.chmod(path, mode)
    return path


OAUTH = {"type": "authorized_user", "client_id": "c", "client_secret": "s", "token_uri": "https://oauth2.googleapis.com/token",
         "refresh_token": "rt", "scopes": SCOPES}  # fmt: skip


def test_a_valid_key_gives_drive_readonly_credentials_and_the_email_without_any_network(
    tmp_path, monkeypatch
):
    import socket

    def no_network(*a, **k):
        raise AssertionError("the loader must not touch the network")

    monkeypatch.setattr(socket, "create_connection", no_network)
    loaded = load_service_account(write(tmp_path / "sa.json", make_key()))
    assert loaded is not None
    creds, email = loaded
    assert email == EMAIL and set(creds.scopes or []) == set(SCOPES) == {
        "https://www.googleapis.com/auth/drive.readonly"
    }
    assert creds.service_account_email == EMAIL


def test_absent_or_empty_means_not_set_but_a_bad_file_is_an_error(tmp_path):
    assert load_service_account(tmp_path / "missing.json") is None
    assert load_service_account(write(tmp_path / "empty.json", "")) is None  # a placeholder
    bad = {
        "not json": "{nope",
        "not a service account": json.dumps({"type": "authorized_user"}),
        "missing fields": json.dumps({"type": "service_account", "client_email": EMAIL}),
        "list": "[]",
        "garbage key": json.dumps(
            make_key(private_key="-----BEGIN PRIVATE KEY-----\nxx\n-----END PRIVATE KEY-----\n")
        ),
        "http token uri": json.dumps(make_key(token_uri="http://oauth2.googleapis.com/token")),
        "foreign token uri": json.dumps(make_key(token_uri="https://evil.example.com/token")),
        "empty email": json.dumps(make_key(client_email="")),
    }
    for name, text in bad.items():
        with pytest.raises(AuthError):
            load_service_account(write(tmp_path / "bad.json", text))
        assert name


def test_the_key_file_must_be_a_private_regular_file_we_own(tmp_path):
    key = write(tmp_path / "sa.json", make_key())
    for mode in (0o644, 0o640, 0o604, 0o660):
        os.chmod(key, mode)
        with pytest.raises(AuthError, match="readable by others"):
            load_service_account(key)
    os.chmod(key, 0o600)
    link = tmp_path / "link.json"
    link.symlink_to(key)  # O_NOFOLLOW: a symlink is refused even to a good file
    with pytest.raises(AuthError, match="safely"):
        load_service_account(link)
    d = tmp_path / "adir"
    d.mkdir()
    with pytest.raises(AuthError):
        load_service_account(d)
    big = write(tmp_path / "big.json", "x" * 20_000)
    with pytest.raises(AuthError, match="too large"):
        load_service_account(big)
    st = key.stat()
    assert stat.S_IMODE(st.st_mode) == 0o600 and load_service_account(key) is not None


def test_the_error_text_never_carries_the_key_material(tmp_path):
    info = make_key()
    for text in (
        json.dumps({**info, "private_key": "SECRET-PEM-BODY"}),
        json.dumps({**info, "token_uri": "https://evil.example/SECRET-PEM-BODY"}),
    ):
        with pytest.raises(AuthError) as e:
            load_service_account(write(tmp_path / "k.json", text))
        assert "SECRET-PEM-BODY" not in str(e.value)


def test_the_service_account_wins_when_its_file_exists_else_oauth(tmp_path):
    store = FileStore(tmp_path / "oauth.json")
    store.save(OAUTH)
    sa = tmp_path / "sa.json"
    got = resolve_credentials(str(sa), store)  # no key file: OAuth
    assert got.kind == "oauth_user" and "OAuth" in got.describe()
    write(sa, "")  # an empty placeholder is "not set"
    assert resolve_credentials(str(sa), store).kind == "oauth_user"
    write(sa, make_key())
    got = resolve_credentials(str(sa), store)
    assert got.kind == "service_account" and got.identity == EMAIL
    assert EMAIL in got.describe() and "shared with it" in got.describe()
    write(sa, "{broken")  # a broken key is loud, never a silent fallback to OAuth
    with pytest.raises(AuthError):
        resolve_credentials(str(sa), store)
    # neither configured: the OAuth message
    sa.unlink()
    with pytest.raises(AuthError, match="brain auth"):
        resolve_credentials(str(sa), FileStore(tmp_path / "none.json"))


def test_settings_default_path_and_env_override(monkeypatch, tmp_path):
    monkeypatch.delenv(
        "BRAIN_GOOGLE_SA_KEY_FILE"
    )  # the isolation fixture points it at a missing path
    s = BrainSettings()
    assert s.google_sa_key_file.endswith(
        "/.config/agent-infra/google-service-account.json"
    ) and not s.google_sa_key_file.startswith("~")
    monkeypatch.setenv("BRAIN_GOOGLE_SA_KEY_FILE", str(tmp_path / "k.json"))
    assert BrainSettings().google_sa_key_file == str(tmp_path / "k.json")


def test_brain_auth_check_reports_which_credentials_and_the_service_account_email(
    tmp_path, monkeypatch
):
    sa = write(tmp_path / "sa.json", make_key())
    monkeypatch.setenv("BRAIN_GOOGLE_SA_KEY_FILE", str(sa))
    monkeypatch.setenv("BRAIN_TOKEN_FILE", str(tmp_path / "none.json"))
    refreshed = []
    monkeypatch.setattr(
        cli, "check_credentials", lambda creds: refreshed.append(creds)
    )  # the only network step
    r = CliRunner().invoke(cli.app, ["auth", "--check"])
    assert r.exit_code == 0, r.output
    assert f"service account {EMAIL}" in r.output and len(refreshed) == 1
    assert "BEGIN PRIVATE KEY" not in r.output
    # OAuth in use when there is no key file
    sa.unlink()
    FileStore(tmp_path / "oauth.json").save(OAUTH)
    monkeypatch.setenv("BRAIN_TOKEN_FILE", str(tmp_path / "oauth.json"))
    monkeypatch.setattr(brain_auth, "load_credentials", lambda store: object())
    r = CliRunner().invoke(cli.app, ["auth", "--check"])
    assert r.exit_code == 0 and "OAuth user" in r.output


def test_status_shows_the_service_account_without_network(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_GOOGLE_SA_KEY_FILE", str(write(tmp_path / "sa.json", make_key())))
    monkeypatch.setenv("BRAIN_STATE_PATH", str(tmp_path / "state.db"))
    r = CliRunner().invoke(cli.app, ["status"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["credentials"] == f"service account {EMAIL}"


def test_brain_mcp_read_note_gets_a_drive_client_from_the_key_and_is_unconfigured_without_one(
    tmp_path, monkeypatch
):
    from brain.drive import GoogleDrive
    from brain.mcp.__main__ import note_source
    from brain.mcp.config import BrainMcpSettings
    from brain.mcp.source import NotConfiguredSource

    built = []
    monkeypatch.setattr(
        GoogleDrive,
        "from_credentials",
        classmethod(lambda cls, creds: built.append(creds) or "DRIVE"),
    )
    monkeypatch.setenv("BRAIN_TOKEN_FILE", str(tmp_path / "none.json"))
    no_key = BrainMcpSettings(google_sa_key_file=str(tmp_path / "absent.json"))
    assert isinstance(note_source(no_key), NotConfiguredSource) and built == []
    key = write(tmp_path / "sa.json", make_key())
    assert note_source(BrainMcpSettings(google_sa_key_file=str(key))) == "DRIVE"
    assert built and set(built[0].scopes) == set(SCOPES)
    os.chmod(key, 0o644)  # a loose key file: refused, read_note says Drive is not configured
    assert isinstance(
        note_source(BrainMcpSettings(google_sa_key_file=str(key))), NotConfiguredSource
    )
