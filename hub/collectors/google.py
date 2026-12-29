"""What the collectors ask Google, and the one real client. Read only, two separate sign-ins: gmail.readonly, calendar.readonly.

The answers are Google's own JSON, one page a call; `pages` walks them with a cap. An error is a GoogleError with a short code:
Google's own error text holds the request (ids, a calendar's address), so it never leaves this module.

`RealGoogle` reads each token from the Keychain by item name (base64 JSON, as brain/auth.py KeychainStore writes it) and touches
nothing until its first call. Signing in is Ayman's step: docs/runbooks/collectors.md."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Any, Literal, Protocol

from hub.delivery.wake import keychain_secret
from hub.items.store import iso

Which = Literal["gmail", "calendar", "drive"]
Kind = Literal["signed_out", "rate_limited", "transient", "gone"]
SCOPES: dict[Which, str] = {
    "gmail": "https://www.googleapis.com/auth/gmail.readonly",
    "calendar": "https://www.googleapis.com/auth/calendar.readonly",
    "drive": "https://www.googleapis.com/auth/drive.readonly",
}
CALL_S = 20  # one call; the socket gives up a little earlier, so no thread is left behind
PAGE = {"history": 500, "messages": 500, "events": 250, "changes": 100}
# the only headers asked for: Gmail sends no others, and no body
HEADERS = (
    "From",
    "To",
    "Cc",
    "Subject",
    "Message-ID",
    "Authentication-Results",
    "Received",
    "List-Unsubscribe",
    "List-Id",
    "Precedence",
    "Auto-Submitted",
    "Feedback-ID",
    "X-Account-Notification-Type",
    "Content-Type",
    "Content-Class",
    "Sender",
)
_FILE = (
    "id,name,mimeType,size,trashed,createdTime,modifiedTime,sharedWithMeTime,"
    "lastModifyingUser(emailAddress,displayName,me)"
)
_LIMIT_REASONS = (
    "ratelimitexceeded",
    "userratelimitexceeded",
    "quotaexceeded",
    "dailylimitexceeded",
)
_DEAD_GRANT = (
    "invalid_grant",
    "invalid_client",
    "unauthorized_client",
    "deleted_client",
    "Reauth",
)


class GoogleError(Exception):
    """`kind`: signed_out (only a new sign-in helps), rate_limited, transient (anything else), gone (404/410: no such thing).
    `token`: the id of the token that was refused."""

    def __init__(self, kind: Kind, code: str, token: str = "") -> None:
        super().__init__(code)
        self.kind, self.token = kind, token


class Google(Protocol):
    async def token_id(self, which: Which) -> str:
        """Which token is stored now ("" = none): it changes when he signs in again."""
        ...

    async def signed_in(self, which: Which) -> bool:
        """Is a token for exactly this read-only scope stored? Asks nobody but the Keychain."""
        ...

    async def start_page_token(self) -> str:
        """Drive: where the changes start that are still to come."""
        ...

    async def changes(self, page_token: str) -> dict[str, Any]:
        """Drive: one page of changes. gone = the token is no longer taken."""
        ...

    async def file(self, file_id: str) -> dict[str, Any]: ...

    async def export(self, file_id: str, limit: int) -> str:
        """A Google Doc as plain text, at most `limit` characters."""
        ...

    async def download(self, file_id: str, limit: int) -> str:
        """A plain text file's first `limit` characters."""
        ...

    async def profile(self) -> dict[str, Any]: ...

    async def history(self, start: str, page: str | None) -> dict[str, Any]:
        """Messages added since `start`. gone = `start` is too old."""
        ...

    async def messages(self, since: datetime, page: str | None) -> dict[str, Any]: ...

    async def message(self, message_id: str, full: bool) -> dict[str, Any]:
        """Header fields only, unless `full`."""
        ...

    async def events(
        self, calendar_id: str, since: datetime, until: datetime, page: str | None
    ) -> dict[str, Any]: ...

    async def event(self, calendar_id: str, event_id: str) -> dict[str, Any]: ...


async def pages(
    fetch: Callable[[str | None], Awaitable[dict[str, Any]]], cap: int
) -> tuple[list[dict[str, Any]], bool]:
    """Every page, and whether that is all of them. An error on any page is raised: there is no half answer."""
    out: list[dict[str, Any]] = []
    token: str | None = None
    while len(out) < cap:
        out.append(await fetch(token))
        token = out[-1].get("nextPageToken")
        if not token:
            return out, True
    return out, False


def classify(error: Exception, token: str) -> GoogleError:
    from google.auth.exceptions import RefreshError
    from googleapiclient.errors import HttpError

    if isinstance(error, GoogleError):
        return error
    if isinstance(error, TimeoutError):
        return GoogleError("transient", "timeout")
    if isinstance(error, RefreshError):
        if any(word in str(error) for word in _DEAD_GRANT):
            return GoogleError("signed_out", "invalid_grant", token)
        return GoogleError("transient", "refresh_failed")
    if isinstance(error, HttpError):
        status = int(error.resp.status)
        raw = error.content or b""
        said = (raw if isinstance(raw, bytes) else str(raw).encode()).decode("utf-8", "replace")
        said = said.lower()
        if status in (404, 410):
            return GoogleError("gone", f"http_{status}")
        if status == 429 or (status == 403 and any(r in said for r in _LIMIT_REASONS)):
            return GoogleError("rate_limited", f"http_{status}")
        # one file he may see but not open is not a sign-in that died
        if status == 401 or (
            status == 403 and "insufficient" in said and "insufficientfilepermissions" not in said
        ):
            return GoogleError("signed_out", f"http_{status}", token)
        return GoogleError("transient", f"http_{status}")
    return GoogleError("transient", type(error).__name__)


def _id(secret: str | None) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()[:16] if secret else ""


def token_info(secret: str | None, which: Which) -> dict[str, Any]:
    """The stored token, if it is for exactly this one read-only scope."""
    token = _id(secret)
    if not secret:
        raise GoogleError("signed_out", "no_token", token)
    try:
        info = json.loads(base64.b64decode(secret, validate=True))
        scopes, refresh = info["scopes"], info["refresh_token"]
    except (ValueError, KeyError, TypeError):
        raise GoogleError("signed_out", "bad_token", token) from None
    if scopes != [SCOPES[which]] or not refresh:
        raise GoogleError("signed_out", "scope_refused", token)
    return info


class RealGoogle:
    def __init__(
        self,
        items: Mapping[Which, str],
        *,
        secret: Callable[[str], str | None] = keychain_secret,
    ) -> None:
        self._items, self._secret = dict(items), secret
        self._open: dict[Which, tuple[str, Any, Any]] = {}  # token id, credentials, service
        # both write whole request addresses into the log below this level
        for name in ("googleapiclient", "google"):
            logging.getLogger(name).setLevel(logging.WARNING)

    async def token_id(self, which: Which) -> str:
        return _id(await asyncio.to_thread(self._secret, self._items[which]))

    def _service(self, which: Which) -> tuple[str, Any, Any]:
        if which in self._open:
            return self._open[which]
        import httplib2
        from google.oauth2.credentials import Credentials
        from google_auth_httplib2 import Request
        from googleapiclient.discovery import build

        secret = self._secret(self._items[which])
        info, token = token_info(secret, which), _id(secret)
        # asked for by name: the access token can never do more than this, whatever was once granted
        creds = Credentials.from_authorized_user_info(info, scopes=[SCOPES[which]])
        try:
            creds.refresh(Request(httplib2.Http(timeout=CALL_S - 5)))
        except Exception as e:
            raise classify(e, token) from None
        if creds.granted_scopes is not None and set(creds.granted_scopes) != {SCOPES[which]}:
            raise GoogleError("signed_out", "scope_refused", token)
        name, version = {"gmail": ("gmail", "v1"), "calendar": ("calendar", "v3")}.get(
            which, ("drive", "v3")
        )
        service = build(name, version, credentials=creds, cache_discovery=False)
        self._open[which] = (token, creds, service)
        return self._open[which]

    async def signed_in(self, which: Which) -> bool:
        try:
            token_info(await asyncio.to_thread(self._secret, self._items[which]), which)
        except GoogleError:
            return False
        return True

    def _blocking(self, which: Which, request: Callable[[Any], Any]) -> Any:
        import httplib2
        from google_auth_httplib2 import AuthorizedHttp

        token, creds, service = self._service(which)
        try:
            # a connection of its own: httplib2 is not safe to share with a call that timed out
            http = AuthorizedHttp(creds, http=httplib2.Http(timeout=CALL_S - 5))
            return request(service).execute(http=http)
        except Exception as e:
            error = classify(e, token)
            if error.kind == "signed_out":
                self._open.pop(which, None)  # the next call reads the Keychain again
            raise error from None

    async def _call(self, which: Which, request: Callable[[Any], Any]) -> Any:
        try:
            async with asyncio.timeout(CALL_S):
                return await asyncio.to_thread(self._blocking, which, request)
        except TimeoutError:
            raise GoogleError("transient", "timeout") from None

    async def profile(self) -> dict[str, Any]:
        return await self._call("gmail", lambda s: s.users().getProfile(userId="me"))

    async def history(self, start: str, page: str | None) -> dict[str, Any]:
        return await self._call(
            "gmail",
            lambda s: (
                s.users()
                .history()
                .list(
                    userId="me",
                    startHistoryId=start,
                    historyTypes=["messageAdded"],
                    maxResults=PAGE["history"],
                    pageToken=page,
                )
            ),
        )

    async def messages(self, since: datetime, page: str | None) -> dict[str, Any]:
        return await self._call(
            "gmail",
            lambda s: (
                s.users()
                .messages()
                .list(
                    userId="me",
                    q=f"after:{int(since.timestamp())}",
                    maxResults=PAGE["messages"],
                    pageToken=page,
                )
            ),
        )

    async def message(self, message_id: str, full: bool) -> dict[str, Any]:
        how: dict[str, Any] = (
            {"format": "full"} if full else {"format": "metadata", "metadataHeaders": list(HEADERS)}
        )
        fields = "id,threadId,labelIds,internalDate,payload"  # not the snippet: that is body text
        return await self._call(
            "gmail",
            lambda s: s.users().messages().get(userId="me", id=message_id, fields=fields, **how),
        )

    async def events(
        self, calendar_id: str, since: datetime, until: datetime, page: str | None
    ) -> dict[str, Any]:
        return await self._call(
            "calendar",
            lambda s: s.events().list(
                calendarId=calendar_id,
                timeMin=iso(since),
                timeMax=iso(until),
                singleEvents=True,
                showDeleted=False,
                maxResults=PAGE["events"],
                pageToken=page,
            ),
        )

    async def event(self, calendar_id: str, event_id: str) -> dict[str, Any]:
        return await self._call(
            "calendar", lambda s: s.events().get(calendarId=calendar_id, eventId=event_id)
        )

    async def start_page_token(self) -> str:
        got = await self._call(
            "drive", lambda s: s.changes().getStartPageToken(supportsAllDrives=True)
        )
        return str(got["startPageToken"])

    async def changes(self, page_token: str) -> dict[str, Any]:
        return await self._call(
            "drive",
            lambda s: s.changes().list(
                pageToken=page_token,
                pageSize=PAGE["changes"],
                includeRemoved=False,
                includeItemsFromAllDrives=True,
                supportsAllDrives=True,
                fields=f"nextPageToken,newStartPageToken,changes(fileId,removed,file({_FILE}))",
            ),
        )

    async def file(self, file_id: str) -> dict[str, Any]:
        return await self._call(
            "drive",
            lambda s: s.files().get(fileId=file_id, fields=_FILE, supportsAllDrives=True),
        )

    async def export(self, file_id: str, limit: int) -> str:
        raw = await self._call(
            "drive", lambda s: s.files().export(fileId=file_id, mimeType="text/plain")
        )
        return _decoded(raw, limit)

    async def download(self, file_id: str, limit: int) -> str:
        def first_part(s: Any) -> Any:
            request = s.files().get_media(fileId=file_id, supportsAllDrives=True)
            request.headers["range"] = f"bytes=0-{limit * 4 - 1}"  # 4 bytes a character at most
            return request

        return _decoded(await self._call("drive", first_part), limit)


def _decoded(raw: Any, limit: int) -> str:
    data = raw if isinstance(raw, bytes) else str(raw).encode("utf-8", "replace")
    return data[: limit * 4].decode("utf-8", "replace").removeprefix("\ufeff")[:limit]
