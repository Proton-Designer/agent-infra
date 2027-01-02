"""TASK-236: brain-mcp's admin views. Service token only, loopback only, off by default; restricted notes are counted but never
named; dismissing changes only the local findings row."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from brain import findings
from brain.mcp import admin
from brain.mcp.app import create_app
from brain.usage import UsageLog
from tests.brain.mcp_fakes import FakeReader, FakeSource, N

FID, OTHER = "a" * 24, "b" * 24


def notes() -> list[N]:
    return [
        N("d1", "Alpha", "business", summary="SECRET-SUMMARY", links=["d2"], stubs=["Missing"]),
        N("d2", "Beta", "business", superseded=True),
        N("d3", "Lonely", "business"),
        N("d4", "PRIVATE-DEEN-TITLE", "personal/deen"),
    ]


def state_db(tmp_path) -> str:
    path = str(tmp_path / "indexer.db")
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE findings (id TEXT PRIMARY KEY, kind TEXT, note TEXT, evidence_hash TEXT, first_seen TEXT, last_seen TEXT,"
        " state TEXT DEFAULT 'open', reason TEXT)"
    )
    for fid, kind, note in ((FID, "orphan", "d3"), (OTHER, "oversize", "d4")):
        db.execute(
            "INSERT INTO findings(id, kind, note, evidence_hash, first_seen, last_seen) VALUES (?,?,?,'h','2026-11-01','2026-11-02')",
            (fid, kind, note),
        )
    db.commit()
    db.close()
    return path


async def test_the_numbers_come_from_the_graph_and_name_nothing_restricted(tmp_path):
    reader = FakeReader(notes())
    got = await admin.graph_health(reader)
    assert got["notes"] == 4 and got["by_status"] == {"none": 3, "superseded": 1}
    assert got["links"] == 1 and got["orphan_pct"] == 50.0 and got["dead_link_pct"] == 50.0
    listed = await admin.finding_list(reader, state_db(tmp_path), None, "open")
    text = json.dumps(listed)
    assert "Lonely" in text and "PRIVATE-DEEN-TITLE" not in text and "d4" not in text
    assert admin.HIDDEN in text and listed["open_by_kind"] == {"orphan": 1, "oversize": 1}


async def test_usage_says_who_retrieved_and_read_and_hides_restricted_titles(tmp_path):
    path = str(tmp_path / "usage.db")
    log = UsageLog(path)
    log.record(
        "w1",
        "search_notes",
        {"query": "SECRET-QUERY"},
        {"results": [{"drive_id": "d1"}, {"drive_id": "d4"}]},
    )
    log.record("w1", "read_note", {"drive_id": "d1"}, {})
    log.close()
    got = await admin.usage(FakeReader(notes()), path, True)
    assert got["agents"] == [{"agent": "w1", "retrieved": 2, "read": 1}]
    text = json.dumps(got)
    assert "SECRET-QUERY" not in text and "PRIVATE-DEEN-TITLE" not in text
    assert "off" in await admin.usage(FakeReader(notes()), path, False)


def test_dismiss_writes_only_its_own_db_and_never_the_findings_store(tmp_path):
    path = state_db(tmp_path)
    before = Path(path).read_bytes()
    os.chmod(path, 0o400)  # brain-mcp's mount of the indexer's state is read only
    assert findings.dismiss(path, FID) is True and findings.dismiss(path, FID) is False
    assert findings.dismiss(path, "x'; DROP TABLE findings;--") is False
    assert findings.dismiss(path, "f" * 24) is False  # no such finding: nothing recorded
    assert Path(path).read_bytes() == before
    assert [f["id"] for f in findings.read(path) or []] == [OTHER]
    assert [(f["id"], f["state"]) for f in findings.read(path, state="dismissed") or []] == [
        (FID, "dismissed")
    ]
    assert sum((findings.counts(path) or {}).values()) == 1
    store = findings.dismissals_path(path)
    assert os.stat(store).st_mode & 0o777 == 0o600
    assert list(sqlite3.connect(store).execute("SELECT id FROM dismissed")) == [(FID,)]
    none = tmp_path / "other" / "none.db"
    assert findings.dismiss(str(none), FID) is False and not none.parent.exists()


@pytest.mark.guard
def test_brain_mcp_mounts_the_indexer_state_read_only():
    compose = (Path(__file__).resolve().parents[2] / "compose.yaml").read_text()
    block = compose.split("\n  brain-mcp:\n")[1].split("\n    secrets:\n")[0]
    assert "indexer-state:/state:ro" in block and "brain-dismissals:/dismissals" in block


def test_the_eval_baseline_is_numbers_with_its_draft_label(tmp_path):
    assert "off" in admin.last_eval(str(tmp_path / "no.json"))
    p = tmp_path / "report.json"
    p.write_text(
        json.dumps(
            {
                "labels": "DRAFT LABELS: not usable",
                "configs": {
                    "v1": {
                        "overall": {
                            "questions": 3,
                            "ndcg": 0.5,
                            "recall": 0.4,
                            "tokens": 90,
                            "empty": 0,
                        }
                    }
                },
                "questions": ["q"],
            }
        )
    )
    got = admin.last_eval(str(p))
    assert got["draft"] and got["configs"]["v1"]["ndcg"] == 0.5 and "questions" not in got


class Auth:  # stands in for HubAuth: only these two are used by the admin routes
    def is_service_token(self, t: str) -> bool:
        return t == "svc"

    def clear(self) -> int:
        return 0


def app(tmp_path, **kw):
    auth: Any = Auth()
    source: Any = SimpleNamespace()
    return create_app(FakeReader(notes()), source, auth, state_path=state_db(tmp_path), **kw)


async def get(a, path, method="GET", **headers):
    import httpx

    transport = httpx.ASGITransport(app=a, client=("127.0.0.1", 5000))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8710") as c:
        return await c.request(method, path, headers=headers)


async def test_the_routes_exist_only_when_on_and_only_for_the_service_token_on_loopback(tmp_path):
    off = app(tmp_path)
    assert (await get(off, "/admin/health", authorization="Bearer svc")).status_code == 404
    (tmp_path / "indexer.db").unlink()
    on = app(tmp_path, admin_views=True)
    for path, method in (
        ("/admin/health", "GET"),
        ("/admin/findings", "GET"),
        (f"/admin/findings/{FID}/dismiss", "POST"),
    ):
        assert (await get(on, path, method)).status_code == 401
        assert (await get(on, path, method, authorization="Bearer other")).status_code == 401
        proxied = {"authorization": "Bearer svc", "x-forwarded-for": "1.2.3.4"}
        assert (await get(on, path, method, **proxied)).status_code == 404
    ok = await get(on, "/admin/health", authorization="Bearer svc")
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["graph"]["notes"] == 4 and body["index"] == {"off": "BRAIN_INDEX_NOTE is off"}
    assert "off" in body["usage"] and "off" in body["eval"]
    assert "SECRET-SUMMARY" not in ok.text
    done = await get(on, f"/admin/findings/{FID}/dismiss", "POST", authorization="Bearer svc")
    assert done.status_code == 200 and done.json() == {"dismissed": True}


@pytest.mark.parametrize("bad", ["short", "z" * 24])
async def test_a_bad_finding_id_is_not_found(tmp_path, bad):
    on = app(tmp_path, admin_views=True)
    assert (
        await get(on, f"/admin/findings/{bad}/dismiss", "POST", authorization="Bearer svc")
    ).status_code == 404


async def test_the_brain_page_offers_a_marked_note_only_on_his_press(tmp_path):
    reader = FakeReader(notes())
    marked = [
        {"drive_id": "m1", "title": "Pricing", "domain": "business", "tags": ["company"], "summary": "three tiers"},
        {"drive_id": "m2", "title": "Bank details", "domain": "business", "tags": ["company"], "summary": ""},
    ]  # fmt: skip

    async def business_notes(a):
        return marked

    reader.business_notes = business_notes  # type: ignore[attr-defined]
    answers = tmp_path / "answers.json"
    auth = SimpleNamespace(is_service_token=lambda t: t == "svc")
    for on in (False, True):
        app = create_app(
            reader, FakeSource({}), auth, admin_views=True, state_path=str(tmp_path / "s.db"),
            company_answers=str(answers) if on else None,
        )  # type: ignore[arg-type]  # fmt: skip
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8710"
        ) as c:
            if not on:
                assert (
                    await c.get("/admin/company", headers={"authorization": "Bearer svc"})
                ).status_code == 404
                continue
            assert (await c.get("/admin/company")).status_code == 401
            head = {"authorization": "Bearer svc"}
            got = (await c.get("/admin/company", headers=head)).json()
            assert [(r["id"], r["doubtful"]) for r in got["waiting"]] == [
                ("m2", True),
                ("m1", False),
            ]
            assert got["offered"] == 0 and "three tiers" not in json.dumps(got)  # titles only
            assert (await c.post("/admin/company/m1/offer", headers=head)).json() == {"done": True}
            assert (await c.post("/admin/company/m2/keep", headers=head)).json() == {"done": True}
            assert (await c.post("/admin/company/zz/offer", headers=head)).status_code == 404
            after = (await c.get("/admin/company", headers=head)).json()
            assert after == {"waiting": [], "offered": 1, "kept": 1}
