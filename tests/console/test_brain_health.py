"""TASK-236: the Brain tab's health, findings, usage and eval panels: owner only, untrusted titles escaped, a source that is off
says so, and Dismiss is a CSRF-checked, audited call to brain-mcp."""

from __future__ import annotations

import os

import httpx

from tests.console.test_console import HX, client, login

FID = "c" * 24
HEALTH = {
    "graph": {"notes": 74, "by_status": {"none": 70, "superseded": 4}, "links": 120, "links_per_note": 1.62, "orphan_pct": 5.4,
              "dead_link_pct": 2.0, "with_sources_pct": None, "capped": False},
    "open_findings": {"orphan": 3},
    "index": {"off": "BRAIN_INDEX_NOTE is off"},
    "usage": {"days": 7, "tokens_per_call": {"search_notes": {"calls": 12, "p50": 300, "p95": 900}}, "search_then_read_rate": 0.5,
              "agents": [{"agent": "w1", "retrieved": 9, "read": 2}],
              "noisy": [{"title": "<script>x</script>", "url": "https://evil.example/x", "retrieved": 4}], "gate": []},
    "eval": {"labels": "DRAFT LABELS: not usable for any decision", "draft": True, "at": 1795000000,
             "configs": {"v1": {"questions": 40, "ndcg": 0.61, "recall": 0.7, "tokens": 412.4}}},
}  # fmt: skip
LISTED = {"findings": [{"id": FID, "kind": "orphan", "state": "open", "first_seen": "2026-11-20T00:00:00Z",
                        "notes": [{"title": "Lonely", "url": "https://drive.google.com/file/d/abc/view"}]}],
          "open_by_kind": {"orphan": 1}}  # fmt: skip


def brain(seen: list, status: int = 200) -> httpx.AsyncClient:
    def handle(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path, req.headers.get("authorization")))
        if status != 200:
            return httpx.Response(status, json={})
        if req.method == "POST":
            return httpx.Response(200, json={"dismissed": True})
        return httpx.Response(200, json=HEALTH if req.url.path == "/admin/health" else LISTED)

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def configure(hub, tmp_path, seen: list, status: int = 200) -> None:
    token = tmp_path / "svc"
    token.write_text("ahk_service\n")
    os.chmod(token, 0o600)
    hub.app.state.settings.brain_mcp_url = "http://127.0.0.1:8710"
    hub.app.state.settings.brain_service_token_file = str(token)
    hub.app.state.brain_admin_client = brain(seen, status)


async def test_the_panels_show_numbers_escape_titles_and_say_what_is_off(hub, tmp_path):
    seen: list = []
    configure(hub, tmp_path, seen)
    c = await login(hub)
    page = (await c.get("/dashboard/brain")).text
    assert (
        'hx-get="/dashboard/brain/health"' in page and 'hx-get="/dashboard/brain/findings"' in page
    )
    html = (await c.get("/dashboard/brain/health")).text
    for part in (
        "74",
        "1.62",
        "5.4%",
        "not tracked in the graph yet",
        "off: BRAIN_INDEX_NOTE is off",
        "search_notes",
        "w1",
        "DRAFT labels",
        "0.610",
    ):
        assert part in html, part
    assert "<script>x" not in html and "evil.example" not in html
    listed = (await c.get("/dashboard/brain/findings")).text
    assert "Lonely" in listed and f"/dashboard/brain/findings/{FID}/dismiss" in listed
    assert all(a == "Bearer ahk_service" for _, _, a in seen)
    assert "ahk_service" not in html + listed + page


async def test_owner_only_csrf_and_an_audited_dismiss(hub, tmp_path):
    seen: list = []
    configure(hub, tmp_path, seen)
    anon = client(hub.app)
    for path in ("/dashboard/brain/health", "/dashboard/brain/findings"):
        assert (await anon.get(path)).status_code in (303, 401, 403)
    assert (
        await anon.post(f"/dashboard/brain/findings/{FID}/dismiss", headers=HX)
    ).status_code in (303, 401, 403)
    c = await login(hub)
    url = f"/dashboard/brain/findings/{FID}/dismiss"
    assert (await c.post(url)).status_code == 403  # no CSRF proof
    assert [m for m, _, _ in seen] == []
    assert (await c.post("/dashboard/brain/findings/nope/dismiss", headers=HX)).status_code == 404
    r = await c.post(url, headers=HX)
    assert r.status_code == 200 and "Dismissed." in r.text
    assert ("POST", f"/admin/findings/{FID}/dismiss", "Bearer ahk_service") in seen
    row = await hub.db.fetchone(
        "SELECT agent_id, target FROM audit_log WHERE action='brain.finding.dismiss'"
    )
    assert row is not None and (row["agent_id"], row["target"]) == ("ayman", FID)


async def test_each_failure_is_said_in_words(hub, tmp_path):
    c = await login(hub)
    assert "no brain service token configured" in (await c.get("/dashboard/brain/health")).text
    for status, words in (
        (404, "BRAIN_ADMIN_VIEWS"),
        (401, "refused the hub"),
        (500, "did not answer"),
    ):
        configure(hub, tmp_path, [], status)
        assert words in (await c.get("/dashboard/brain/health")).text, status


async def test_proposals_show_the_verified_author_and_title_and_deciding_is_owner_only(
    hub, tmp_path
):
    """TASK-246: accept / reject are CSRF-checked, audited calls; the panel never has the proposed text."""
    seen: list = []
    pid = "d" * 24
    row = {"id": pid, "state": "pending", "reason": "", "author": "w1", "op": "edit_note", "at": "2026-11-26T09:00:00Z",
           "accepted_by_owner": False, "title": "<b>Acme</b>"}  # fmt: skip

    def handle(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        if req.method == "POST":
            return httpx.Response(200, json={"done": True})
        return httpx.Response(200, json={"counts": {"pending": 1}, "proposals": [row]})

    configure(hub, tmp_path, [])
    hub.app.state.brain_admin_client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    await hub.make("w1")
    c = await login(hub)
    assert 'hx-get="/dashboard/brain/proposals"' in (await c.get("/dashboard/brain")).text
    html = (await c.get("/dashboard/brain/proposals")).text
    assert (
        "&lt;b&gt;Acme" in html
        and "<b>Acme</b>" not in html
        and "w1" in html
        and "1 pending" in html
    )
    assert f"/dashboard/brain/proposals/{pid}/accept" in html
    url = f"/dashboard/brain/proposals/{pid}/accept"
    assert (await c.post(url)).status_code == 403  # no CSRF header
    assert (await client(hub.app).post(url, headers=HX)).status_code in (303, 401)
    assert (await c.post(f"/dashboard/brain/proposals/{pid}/apply", headers=HX)).status_code == 404
    done = await c.post(url, headers=HX)
    assert done.status_code == 200 and "The librarian applies it" in done.text
    assert [p for m, p in seen if m == "POST"] == [f"/admin/proposals/{pid}/accept"]
    (a,) = await hub.db.fetchall("SELECT * FROM audit_log WHERE action='brain.proposal.accept'")
    assert a["target"] == pid


async def test_the_company_list_shows_titles_with_two_presses_and_nothing_when_off(hub, tmp_path):
    seen: list = []
    configure(hub, tmp_path, seen)

    def handle(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path, req.headers.get("authorization")))
        if req.method == "POST":
            return httpx.Response(200, json={"done": True})
        waiting = [{"id": "m1", "title": "<script>x</script> Pricing", "doubtful": True}]
        return httpx.Response(200, json={"waiting": waiting, "offered": 2, "kept": 1})

    hub.app.state.brain_admin_client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    c = await login(hub)
    html = (await c.get("/dashboard/brain/company")).text
    assert "<script>x" not in html and "look twice" in html and "2 offered" in html
    assert (
        "/dashboard/brain/company/m1/offer" in html and "/dashboard/brain/company/m1/keep" in html
    )
    assert (await c.post("/dashboard/brain/company/m1/offer")).status_code == 403  # no CSRF
    assert "Offered." in (await c.post("/dashboard/brain/company/m1/offer", headers=HX)).text
    assert ("POST", "/admin/company/m1/offer", "Bearer ahk_service") in seen
    hub.app.state.brain_admin_client = brain(seen, 404)
    assert (await c.get("/dashboard/brain/company")).text.strip() == ""
