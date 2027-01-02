import json

import pytest

from brain.drive import (
    SCOPES,
    DriveError,
    FakeDrive,
    GoogleDrive,
    InvalidPageToken,
    convert_http_error,
    to_drive_file,
)
from brain.model import FOLDER_MIME


def test_scope_is_drive_readonly_and_nothing_broader():
    assert SCOPES == ["https://www.googleapis.com/auth/drive.readonly"]


# ---------------------------------------------------------------- FakeDrive semantics
async def test_fake_tree_children_md5_and_download():
    d = FakeDrive()
    root = d.add_folder("Brain")
    sub = d.add_folder("Business", root)
    a = d.add_file("A.md", "hello", root)
    b = d.add_file("B.md", "world", sub)
    native = d.add_native("Sheet", root, "application/vnd.google-apps.spreadsheet")
    kids = {f.name: f for f in await d.list_children(root)}
    assert set(kids) == {"Business", "A.md", "Sheet"}
    assert kids["Business"].is_folder and kids["A.md"].is_markdown
    assert kids["A.md"].md5 == "5d41402abc4b2a76b9719d911017c592"  # md5("hello")
    assert kids["Sheet"].is_google_native and kids["Sheet"].md5 is None
    assert await d.download(a) == b"hello" and await d.download(b) == b"world"
    with pytest.raises(DriveError) as e:
        await d.download(native)
    assert e.value.status == 403 and not e.value.retryable
    assert (await d.get_file("nope")) is None
    assert must(await d.get_file(root)).name == "Brain"


async def test_fake_changes_feed_collapses_per_file_and_pages():
    d = FakeDrive(page_size=2)
    root = d.add_folder("Brain")
    tok = await d.get_start_page_token()
    ids = [d.add_file(f"N{i}.md", f"c{i}", root) for i in range(5)]
    d.edit(ids[0], "changed")  # one entry per file, even though it changed twice
    seen, token = [], tok
    while True:
        page = await d.list_changes(token)
        seen += [c.file_id for c in page.changes]
        if page.new_start_page_token:
            break
        token = page.next_page_token
        assert token
    assert sorted(seen) == sorted(ids) and len(seen) == 5
    # nothing new since the final token
    assert (await d.list_changes(page.new_start_page_token)).changes == []


async def test_fake_change_kinds_trash_remove_move_rename_touch():
    d = FakeDrive()
    root = d.add_folder("Brain")
    f = d.add_file("A.md", "x", root)
    g = d.add_file("G.md", "y", root)
    tok = await d.get_start_page_token()
    d.trash(f)
    d.remove(g)
    page = await d.list_changes(tok)
    by_id = {c.file_id: c for c in page.changes}
    assert must(by_id[f].file).trashed and not by_id[f].removed
    assert by_id[g].removed and by_id[g].file is None
    tok = must(page.new_start_page_token)
    d.rename(f, "B.md")
    d.move(f, d.MY_DRIVE)
    d.touch(f)
    page = await d.list_changes(tok)
    assert len(page.changes) == 1 and must(page.changes[0].file).name == "B.md"
    assert must(page.changes[0].file).parents == [d.MY_DRIVE]


async def test_fake_invalid_token_and_fault_injection():
    d = FakeDrive()
    tok = await d.get_start_page_token()
    d.invalidate_tokens()
    with pytest.raises(InvalidPageToken):
        await d.list_changes(tok)
    with pytest.raises(InvalidPageToken):
        await d.list_changes("garbage")
    assert (await d.list_changes(await d.get_start_page_token())).changes == []
    d.fail_next("download", 429, times=2, retry_after=3)
    root = d.add_folder("B")
    f = d.add_file("A.md", "x", root)
    for _ in range(2):
        with pytest.raises(DriveError) as e:
            await d.download(f)
        assert e.value.retryable and e.value.retry_after == 3
    assert await d.download(f) == b"x"
    assert d.calls["download"] == 3


def must(x):
    assert x is not None
    return x


def test_retryable_classification():
    assert DriveError(429).retryable and DriveError(503).retryable and DriveError(500).retryable
    assert DriveError(403, "userRateLimitExceeded").retryable
    assert DriveError(403, "rateLimitExceeded").retryable
    assert not DriveError(403, "insufficientPermissions").retryable
    assert not DriveError(404).retryable and not DriveError(401).retryable


# ---------------------------------------------------------------- GoogleDrive over a stub service
class _Call:
    def __init__(self, result=None, exc=None):
        self.result, self.exc = result, exc
        self.headers: dict = {}  # a real HttpRequest has headers: the client sets Range on it

    def execute(self):
        if self.exc:
            raise self.exc
        return self.result


class _Resource:
    """Records the kwargs of each call and returns queued results."""

    def __init__(self, log, name, queue):
        self.log, self.name, self.queue = log, name, queue

    def __getattr__(self, method):
        def call(**kw):
            self.log.append((self.name, method, kw))
            item = self.queue[(self.name, method)].pop(0)
            req = _Call(exc=item) if isinstance(item, Exception) else _Call(item)
            self.queue.setdefault(("requests", method), []).append(req)
            return req

        return call


class _Service:
    def __init__(self, queue):
        self.log, self.queue = [], queue

    def files(self):
        return _Resource(self.log, "files", self.queue)

    def changes(self):
        return _Resource(self.log, "changes", self.queue)


RAW_NOTE = {
    "id": "f1",
    "name": "A.md",
    "mimeType": "text/markdown",
    "parents": ["p1"],
    "md5Checksum": "abc",
    "size": "12",
    "modifiedTime": "2026-11-21T10:00:00.000Z",
    "webViewLink": "https://x",
    "trashed": False,
    "lastModifyingUser": {"displayName": "Ayman"},
}


def test_to_drive_file_mapping():
    f = to_drive_file(RAW_NOTE)
    assert (f.drive_id, f.name, f.md5, f.size, f.last_modifying_user) == (
        "f1",
        "A.md",
        "abc",
        12,
        "Ayman",
    )
    assert f.parents == ["p1"] and f.is_markdown
    folder = to_drive_file({"id": "d", "name": "D", "mimeType": FOLDER_MIME})
    assert folder.is_folder and folder.parents == [] and folder.size is None


async def test_google_drive_requests_and_pagination():
    svc = _Service(
        {
            ("files", "list"): [
                {"files": [RAW_NOTE], "nextPageToken": "n2"},
                {"files": [dict(RAW_NOTE, id="f2")]},
            ],
            ("changes", "getStartPageToken"): [{"startPageToken": "77"}],
            ("changes", "list"): [
                {
                    "changes": [
                        {"fileId": "f1", "removed": False, "file": RAW_NOTE},
                        {"fileId": "f9", "removed": True},
                    ],
                    "newStartPageToken": "80",
                }
            ],
            ("files", "get_media"): [b"body"],
        }
    )
    d = GoogleDrive(svc)
    assert await d.get_start_page_token() == "77"
    kids = await d.list_children("p1")
    assert [k.drive_id for k in kids] == ["f1", "f2"]
    q = [kw for (r, m, kw) in svc.log if (r, m) == ("files", "list")]
    assert q[0]["q"] == "'p1' in parents and trashed=false" and q[1]["pageToken"] == "n2"
    assert all(kw["supportsAllDrives"] and kw["pageSize"] == 1000 for kw in q)
    page = await d.list_changes("77")
    assert page.new_start_page_token == "80" and page.next_page_token is None
    assert (
        must(page.changes[0].file).name == "A.md"
        and page.changes[1].removed
        and page.changes[1].file is None
    )
    ch = [kw for (r, m, kw) in svc.log if (r, m) == ("changes", "list")][0]
    assert ch["includeRemoved"] is True and "md5Checksum" in ch["fields"]
    assert await d.download("f1") == b"body"
    with pytest.raises(ValueError):  # ids go into a query string: only [A-Za-z0-9_-] allowed
        await d.list_children("x' or '1'='1")


class _Resp(dict):
    reason = "error"

    def __init__(self, status, **headers):
        super().__init__(**headers)
        self.status = status


def _http_error(status, reason, retry_after=None):
    from googleapiclient.errors import HttpError

    headers = {"retry-after": str(retry_after)} if retry_after else {}
    body = json.dumps({"error": {"message": "m", "errors": [{"reason": reason}]}}).encode()
    return HttpError(_Resp(status, **headers), body)


async def test_google_drive_errors_are_converted():
    svc = _Service(
        {
            ("files", "get"): [
                _http_error(404, "notFound"),
                _http_error(403, "userRateLimitExceeded", 7),
            ],
            ("changes", "list"): [_http_error(410, "invalid")],
        }
    )
    d = GoogleDrive(svc)
    assert await d.get_file("gone") is None  # 404 -> None
    with pytest.raises(DriveError) as e:
        await d.get_file("x")
    assert (
        e.value.retryable and e.value.reason == "userRateLimitExceeded" and e.value.retry_after == 7
    )
    with pytest.raises(InvalidPageToken):
        await d.list_changes("old")
    err = convert_http_error(_http_error(500, "backendError"))
    assert err.retryable and err.status == 500


async def test_download_is_always_ranged_and_bounded():
    from brain.drive import DOWNLOAD_CAP

    svc = _Service({("files", "get_media"): [b"head", b"whole", b"x" * (DOWNLOAD_CAP + 1)]})
    d = GoogleDrive(svc)
    assert await d.download("f1", max_bytes=16 * 1024) == b"head"
    assert await d.download("f1") == b"whole"
    reqs: list = svc.queue[("requests", "get_media")]  # type: ignore[assignment]
    assert reqs[0].headers["Range"] == f"bytes=0-{16 * 1024 - 1}"
    assert reqs[1].headers["Range"] == f"bytes=0-{DOWNLOAD_CAP}"  # one byte past the cap: detect it
    with pytest.raises(DriveError) as e:  # a server that ignores Range and returns too much
        await d.download("f1")
    assert e.value.status == 413 and not e.value.retryable


async def test_fake_drive_applies_the_same_cap():
    from brain.drive import DOWNLOAD_CAP

    d = FakeDrive()
    root = d.add_folder("B")
    big = d.add_file("Big.md", b"x" * (DOWNLOAD_CAP + 1), root)
    with pytest.raises(DriveError):
        await d.download(big)
    assert len(await d.download(big, max_bytes=10)) == 10


async def test_me_is_the_brains_own_edit_only_with_the_brains_own_sign_in():
    """With a person's sign-in Drive's "me" is that person: their edits must still call a pass."""
    raw = dict(RAW_NOTE, lastModifyingUser={"displayName": "Someone", "me": True})
    for own in (False, True):
        svc = _Service({("files", "list"): [{"files": [raw]}]})
        [got] = await GoogleDrive(svc, own_sign_in=own).list_children("p1")
        assert got.mine is own
