"""The real client's Drive part and the sign-in script, with nothing sent anywhere."""

from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hub.collectors.google import SCOPES, GoogleError, RealGoogle, classify, token_info

ROOT = Path(__file__).resolve().parents[2]


def secret(*scopes: str) -> str:
    info = {"scopes": list(scopes), "refresh_token": "r", "client_id": "c", "client_secret": "s"}
    return base64.b64encode(json.dumps(info).encode()).decode()


@pytest.mark.parametrize(
    "stored",
    [
        secret("https://www.googleapis.com/auth/drive"),
        secret(SCOPES["drive"], "https://www.googleapis.com/auth/drive.file"),
        secret(SCOPES["gmail"]),
    ],
)
async def test_a_drive_token_for_anything_but_read_only_is_refused(stored):
    with pytest.raises(GoogleError) as e:
        token_info(stored, "drive")
    assert e.value.kind == "signed_out"
    assert not await RealGoogle({"drive": "item"}, secret=lambda _: stored).signed_in("drive")


async def test_signed_in_means_exactly_the_one_scope():
    stored = {"a": secret(SCOPES["drive"])}
    google = RealGoogle({"drive": "a"}, secret=stored.get)
    assert await google.signed_in("drive")
    stored.clear()
    assert not await google.signed_in("drive")


def test_a_file_he_may_not_open_is_no_dead_sign_in():
    from googleapiclient.errors import HttpError

    def refused(reason: str) -> Exception:
        return HttpError(SimpleNamespace(status=403, reason="x"), reason.encode())  # type: ignore[arg-type]

    assert classify(refused("insufficientFilePermissions"), "t").kind == "transient"
    assert classify(refused("insufficientPermissions"), "t").kind == "signed_out"


def script() -> Any:
    spec = importlib.util.spec_from_file_location(
        "board_connect_google", ROOT / "scripts/board_connect_google.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("kind", "account", "item"),
    [
        ("gmail", "personal", "own-gmail-item"),
        ("gmail", "business", "agent-hub-collect-gmail-business"),
        ("calendar", "personal", "own-calendar-item"),
        ("drive", "personal", "agent-hub-collect-drive"),
    ],
)
def test_the_script_asks_for_one_read_only_scope_and_saves_it(tmp_path, kind, account, item):
    client = tmp_path / "client.json"
    client.write_text(json.dumps({"installed": {"client_id": "c", "client_secret": "s"}}))
    asked, saved = [], {}

    def sign(_path: Path, scope: str) -> str:
        asked.append(scope)
        return "refresh"

    def store(name: str) -> Any:
        return SimpleNamespace(save=lambda info: saved.update({name: info}))

    settings = SimpleNamespace(
        collect_gmail_item="own-gmail-item", collect_calendar_item="own-calendar-item"
    )
    got = script().run(
        [kind, account], sign=sign, store=store, client_file=client, settings=settings
    )
    assert got == item and asked == [SCOPES[kind]]
    assert saved[item]["scopes"] == [SCOPES[kind]] and saved[item]["refresh_token"] == "refresh"


def test_the_script_knows_only_the_sources_there_are():
    with pytest.raises(SystemExit):
        script().run(["drive", "business"])
    with pytest.raises(SystemExit):
        script().run(["imessage", "personal"])
