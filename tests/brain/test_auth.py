import base64
import json
import os
import stat
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from brain.auth import (
    AuthError,
    ChainStore,
    FileStore,
    KeychainStore,
    authorized_user_info,
    default_store,
    load_credentials,
    run_auth_flow,
)
from brain.drive import SCOPES, AuthExpired, GoogleDrive

INFO = {
    "type": "authorized_user",
    "client_id": "cid",
    "client_secret": "csecret",
    "token_uri": "https://oauth2.googleapis.com/token",
    "refresh_token": "rt-123",
    "scopes": SCOPES,
}


# ---------------------------------------------------------------- file store
def test_file_store_is_0600_in_a_0700_directory_and_roundtrips(tmp_path):
    s = FileStore(tmp_path / "cfg" / "brain-token.json")
    assert s.load() is None
    s.save(INFO)
    assert stat.S_IMODE(s.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(s.path.parent.stat().st_mode) == 0o700
    assert s.load() == INFO
    assert not list(s.path.parent.glob("*.tmp"))  # atomic replace left nothing behind
    s.delete()
    assert s.load() is None


def test_file_store_born_0600_never_world_readable_even_momentarily(tmp_path):
    s = FileStore(tmp_path / "t.json")
    os.umask(0o000)  # worst case umask: the file must still not be group/other readable
    try:
        s.save(INFO)
    finally:
        os.umask(0o022)
    assert stat.S_IMODE(s.path.stat().st_mode) == 0o600


def test_file_store_refuses_loose_permissions_and_garbage(tmp_path):
    s = FileStore(tmp_path / "t.json")
    s.save(INFO)
    os.chmod(s.path, 0o644)
    with pytest.raises(AuthError, match="readable by others"):
        s.load()
    os.chmod(s.path, 0o600)
    s.path.write_text("not json")
    with pytest.raises(AuthError, match="not valid JSON"):
        s.load()


# ---------------------------------------------------------------- keychain (fake runner only)
class FakeSecurity:
    """Records calls like subprocess.run and keeps one item, like the real `security`."""

    def __init__(self):
        self.calls: list = []
        self.item: str | None = None
        self.fail_add = False

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        if argv[:2] == ["security", "-i"]:
            if self.fail_add:
                return SimpleNamespace(returncode=1, stdout="", stderr="")
            self.item = kw["input"].split("-w ")[1].split()[0]
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if argv[1] == "find-generic-password":
            if self.item is None:
                return SimpleNamespace(returncode=44, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout=self.item + "\n", stderr="")
        if argv[1] == "delete-generic-password":
            self.item = None
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_keychain_secret_goes_on_stdin_never_in_argv():
    run = FakeSecurity()
    k = KeychainStore("agent-infra-brain", "google-drive", run)
    k.save(INFO)
    for argv, _ in run.calls:
        assert "rt-123" not in " ".join(argv) and "csecret" not in " ".join(argv)
    argv, kw = run.calls[0]
    assert argv == ["security", "-i"] and kw["input"].startswith(
        "add-generic-password -a google-drive"
    )
    assert "-U" in kw["input"] and "rt-123" not in kw["input"]  # base64 inside, not plaintext
    assert run.item is not None
    assert json.loads(base64.b64decode(run.item)) == INFO
    assert k.load() == INFO
    k.delete()
    assert k.load() is None  # exit 44 -> not found


def test_keychain_errors_and_bad_names():
    run = FakeSecurity()
    run.fail_add = True
    with pytest.raises(AuthError, match="keychain write failed"):
        KeychainStore("s", "a", run).save(INFO)
    run.item = "!!!not base64!!!"
    with pytest.raises(AuthError, match="not a brain token"):
        KeychainStore("s", "a", run).load()
    with pytest.raises(AuthError):
        KeychainStore("bad name; rm -rf", "a", run)


def test_chain_store_falls_back_to_the_file(tmp_path):
    run = FakeSecurity()
    run.fail_add = True  # keychain unusable (e.g. headless session)
    chain = ChainStore(KeychainStore("s", "a", run), FileStore(tmp_path / "t.json"))
    chain.save(INFO)
    assert FileStore(tmp_path / "t.json").load() == INFO
    assert chain.load() == INFO  # keychain empty -> file
    both_bad = ChainStore(KeychainStore("s", "a", run))
    with pytest.raises(AuthError, match="could not store"):
        both_bad.save(INFO)


def test_default_store_choices(tmp_path, monkeypatch):
    f = str(tmp_path / "t.json")
    assert isinstance(default_store(f, "s", "a", explicit_file=True), FileStore)  # Docker secret
    monkeypatch.setattr(KeychainStore, "available", staticmethod(lambda: False))
    assert isinstance(default_store(f, "s", "a"), FileStore)  # no keychain (Linux/container)
    monkeypatch.setattr(KeychainStore, "available", staticmethod(lambda: True))
    assert isinstance(default_store(f, "s", "a", runner=FakeSecurity()), ChainStore)


# ---------------------------------------------------------------- credentials
def test_load_credentials_requires_exactly_drive_readonly(tmp_path):
    s = FileStore(tmp_path / "t.json")
    with pytest.raises(AuthError, match="brain auth"):
        load_credentials(s)  # nothing saved
    s.save(INFO)
    creds = load_credentials(s)
    assert creds.refresh_token == "rt-123" and list(creds.scopes) == SCOPES
    s.save({**INFO, "scopes": SCOPES + ["https://www.googleapis.com/auth/drive"]})
    with pytest.raises(AuthError, match="exactly the drive.readonly"):
        load_credentials(s)
    s.save({**INFO, "scopes": ["https://www.googleapis.com/auth/drive"]})
    with pytest.raises(AuthError):
        load_credentials(s)
    s.save({**INFO, "refresh_token": ""})
    with pytest.raises(AuthError, match="brain auth"):
        load_credentials(s)


def test_authorized_user_info_always_pins_the_scope():
    info = authorized_user_info({"installed": {"client_id": "c", "client_secret": "s"}}, "rt")
    assert info["scopes"] == SCOPES and info["refresh_token"] == "rt"
    assert info["token_uri"] == "https://oauth2.googleapis.com/token"


# ---------------------------------------------------------------- the interactive flow (faked)
class FakeFlow:
    def __init__(self, creds):
        self.creds, self.kwargs = creds, None

    def run_local_server(self, **kw):
        self.kwargs = kw
        return self.creds


def write_client(tmp_path):
    p = tmp_path / "client.json"
    p.write_text(json.dumps({"installed": {"client_id": "cid", "client_secret": "csecret"}}))
    return str(p)


def test_auth_flow_stores_refresh_token_with_loopback_and_offline_consent(tmp_path):
    flow = FakeFlow(SimpleNamespace(refresh_token="rt-new", scopes=SCOPES))
    store = FileStore(tmp_path / "t.json")
    run_auth_flow(write_client(tmp_path), store, flow_factory=lambda path: flow, open_browser=False)
    saved = store.load()
    assert saved is not None
    assert saved["refresh_token"] == "rt-new" and saved["scopes"] == SCOPES
    assert saved["client_id"] == "cid"
    kw = flow.kwargs
    assert kw is not None
    assert kw["host"] == "127.0.0.1" and kw["bind_addr"] == "127.0.0.1" and kw["port"] == 0
    assert (
        kw["access_type"] == "offline" and kw["prompt"] == "consent" and kw["open_browser"] is False
    )


def test_auth_flow_failures(tmp_path):
    store = FileStore(tmp_path / "t.json")
    with pytest.raises(AuthError, match="NU-3"):
        run_auth_flow(str(tmp_path / "missing.json"), store)
    client = write_client(tmp_path)
    no_refresh = FakeFlow(SimpleNamespace(refresh_token=None, scopes=SCOPES))
    with pytest.raises(AuthError, match="no refresh token"):
        run_auth_flow(client, store, flow_factory=lambda p: no_refresh)
    wide = FakeFlow(
        SimpleNamespace(
            refresh_token="rt", scopes=SCOPES + ["https://www.googleapis.com/auth/drive"]
        )
    )
    with pytest.raises(AuthError, match="extra scopes"):
        run_auth_flow(client, store, flow_factory=lambda p: wide)
    assert store.load() is None  # nothing was stored on any failure


def test_real_flow_factory_asks_for_pkce_and_only_readonly(tmp_path, monkeypatch):
    seen = {}

    class Spy:
        @staticmethod
        def from_client_secrets_file(path, scopes, **kw):
            seen.update(path=path, scopes=scopes, **kw)
            return object()

    import google_auth_oauthlib.flow as gf

    monkeypatch.setattr(gf, "InstalledAppFlow", Spy)
    from brain.auth import _installed_app_flow

    _installed_app_flow("/x/client.json")
    assert seen["scopes"] == SCOPES and seen["autogenerate_code_verifier"] is True


# ---------------------------------------------------------------- expired credentials
async def test_refresh_failure_becomes_auth_expired_and_is_not_retried():
    from google.auth.exceptions import RefreshError

    class Svc:
        def changes(self):
            raise RefreshError("invalid_grant: Token has been expired or revoked.")

    d = GoogleDrive(Svc())
    with pytest.raises(AuthExpired) as e:
        await d.get_start_page_token()
    assert e.value.status == 401 and not e.value.retryable


# ---------------------------------------------------------------- review hardening
def test_read_secret_file_refuses_loose_modes_except_docker_secrets(tmp_path):
    from brain.auth import read_secret_file

    f = tmp_path / "t"
    f.write_text("s3cret\n")
    os.chmod(f, 0o600)
    assert read_secret_file(f) == "s3cret"
    os.chmod(f, 0o640)
    with pytest.raises(AuthError, match="readable by others"):
        read_secret_file(f)
    with pytest.raises(AuthError, match="not found"):
        read_secret_file(tmp_path / "missing")


def test_file_store_leaves_no_tmp_file_when_writing_fails(tmp_path):
    s = FileStore(tmp_path / "t.json")
    with pytest.raises(TypeError):
        s.save({"x": object()})  # not JSON serialisable
    assert list(tmp_path.iterdir()) == []


def test_chain_store_says_why_the_keychain_was_skipped(tmp_path, caplog):
    run = FakeSecurity()
    run.item = "!!!not base64!!!"  # keychain item unusable
    FileStore(tmp_path / "t.json").save(INFO)
    chain = ChainStore(KeychainStore("s", "a", run), FileStore(tmp_path / "t.json"))
    assert chain.load() == INFO
    assert "KeychainStore unusable" in caplog.text and "rt-123" not in caplog.text


def test_neo4j_password_is_a_secret_in_reprs(monkeypatch):
    from brain.config import BrainSettings

    s = BrainSettings(neo4j_password=SecretStr("hunter2-very-secret"))
    assert "hunter2" not in repr(s) and "hunter2" not in str(s.model_dump())
    assert s.neo4j_secret() == "hunter2-very-secret"
