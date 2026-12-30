"""The real client as far as it goes without Google: scopes, tokens, error codes, timeouts, pages."""

from __future__ import annotations

import base64
import json
import time

import httplib2
import pytest
from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.errors import HttpError

from hub.collectors import google
from hub.collectors.google import SCOPES, GoogleError, RealGoogle, classify, pages, token_info

READ = SCOPES["gmail"]


def secret(*scopes: str, refresh: str = "r") -> str:
    info = {
        "type": "authorized_user",
        "client_id": "i",
        "client_secret": "s",
        "refresh_token": refresh,
        "scopes": list(scopes),
    }
    return base64.b64encode(json.dumps(info).encode()).decode()


def test_exactly_the_three_read_only_scopes():
    assert SCOPES == {
        "gmail": "https://www.googleapis.com/auth/gmail.readonly",
        "calendar": "https://www.googleapis.com/auth/calendar.readonly",
        "drive": "https://www.googleapis.com/auth/drive.readonly",
    }


@pytest.mark.parametrize(
    ("stored", "code"),
    [
        (None, "no_token"),
        ("not base64", "bad_token"),
        (secret(), "scope_refused"),
        (secret(READ, "https://www.googleapis.com/auth/gmail.send"), "scope_refused"),
        (secret("https://mail.google.com/"), "scope_refused"),
        (secret(SCOPES["calendar"]), "scope_refused"),
        (secret(READ, refresh=""), "scope_refused"),
    ],
)
async def test_a_token_that_is_not_exactly_right_is_refused_before_any_call(stored, code):
    real = RealGoogle({"gmail": "item"}, secret=lambda _: stored)
    with pytest.raises(GoogleError) as e:
        await real.profile()
    assert (e.value.kind, str(e.value)) == ("signed_out", code)
    assert e.value.token == await real.token_id("gmail")  # so that a new one is noticed


def test_the_right_token_is_accepted():
    assert token_info(secret(READ), "gmail")["refresh_token"] == "r"


async def test_a_grant_that_turns_out_broader_is_refused(monkeypatch):
    def refresh(self, request):
        self.token, self._granted_scopes = "t", [READ, "https://mail.google.com/"]

    monkeypatch.setattr("google.oauth2.credentials.Credentials.refresh", refresh)
    with pytest.raises(GoogleError, match="scope_refused"):
        await RealGoogle({"gmail": "item"}, secret=lambda _: secret(READ)).profile()


@pytest.fixture
def signed_in(monkeypatch):
    """A client with a token, and whatever `answer` puts in place of the network."""

    def refresh(self, request):
        self.token, self._granted_scopes = "t", list(self.scopes)

    monkeypatch.setattr("google.oauth2.credentials.Credentials.refresh", refresh)
    monkeypatch.setattr("google.oauth2.credentials.Credentials.before_request", lambda *a: None)
    asked: list[str] = []

    def answer(reply):
        def request(self, uri, method="GET", **kw):
            asked.append(f"{method} {uri}")
            return reply()

        monkeypatch.setattr(httplib2.Http, "request", request)
        client = RealGoogle(
            {"gmail": "g", "calendar": "c"},
            secret=lambda item: secret(SCOPES["gmail" if item == "g" else "calendar"]),
        )
        return client, asked

    return answer


def ok(body: str = "{}"):
    return lambda: (httplib2.Response({"status": "200"}), body.encode())


async def test_every_call_only_reads_and_asks_for_header_fields(signed_in):
    from tests.collectors.conftest import local

    client, asked = signed_in(ok())
    await client.profile()
    await client.history("5", None)
    await client.messages(local(10), "p2")
    await client.message("m1", False)
    await client.events("primary", local(9), local(10), None)
    await client.event("primary", "e1")
    assert all(a.startswith("GET ") for a in asked) and len(asked) == 6
    assert "startHistoryId=5" in asked[1] and "historyTypes=messageAdded" in asked[1]
    assert f"after%3A{int(local(10).timestamp())}" in asked[2] and "pageToken=p2" in asked[2]
    assert "format=metadata" in asked[3] and "metadataHeaders=Subject" in asked[3]
    assert "snippet" not in asked[3]
    assert "singleEvents=true" in asked[4] and "showDeleted=false" in asked[4]


async def test_an_error_carries_no_address_and_nothing_is_logged(signed_in, caplog):
    caplog.set_level("DEBUG")
    body = b'{"error": {"message": "zanzibar", "code": 500}}'
    client, _ = signed_in(lambda: (httplib2.Response({"status": "500"}), body))
    with pytest.raises(GoogleError) as e:
        await client.event("me@example.test", "e1")
    assert (e.value.kind, str(e.value)) == ("transient", "http_500")
    assert e.value.__suppress_context__
    assert "example.test" not in caplog.text and "zanzibar" not in caplog.text


async def test_a_call_that_hangs_ends(signed_in, monkeypatch):
    monkeypatch.setattr(google, "CALL_S", 0.05)
    client, _ = signed_in(lambda: time.sleep(0.3))
    client._service("gmail")
    with pytest.raises(GoogleError, match="timeout"):
        await client.profile()


def http(status: int, reason: str = "") -> HttpError:
    body = json.dumps({"error": {"errors": [{"reason": reason}]}}).encode()
    return HttpError(httplib2.Response({"status": str(status)}), body)


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (RefreshError("invalid_grant: Token has been expired or revoked."), "signed_out"),
        (RefreshError("<html>502</html>"), "transient"),
        (http(401, "authError"), "signed_out"),
        (http(403, "insufficientPermissions"), "signed_out"),
        (http(403, "userRateLimitExceeded"), "rate_limited"),
        (http(429, "rateLimitExceeded"), "rate_limited"),
        (http(403, "accessNotConfigured"), "transient"),
        (http(404, "notFound"), "gone"),
        (http(410, "deleted"), "gone"),
        (http(503), "transient"),
        (TransportError("x"), "transient"),
        (OSError("x"), "transient"),
        (TimeoutError(), "transient"),
    ],
)
def test_errors(error, kind):
    assert classify(error, "t").kind == kind


async def test_pages_stop_at_the_cap_and_say_so():
    async def more(page):
        return {"nextPageToken": "again"}

    got, whole = await pages(more, 4)
    assert (len(got), whole) == (4, False)
