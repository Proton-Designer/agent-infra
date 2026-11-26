"""TASK-216: capped, paged output behind BRAIN_BUDGETS (off = v1), the usage log (no note text, restricted query text dropped, private
notes forgotten), follow-through and `brain doctor`."""

from __future__ import annotations

import json
import os
import sqlite3
import stat

from brain import doctor
from brain.mcp import budget
from brain.mcp.tools import REGISTRY
from brain.usage import UsageLog, estimate_tokens
from tests.brain.mcp_fakes import N
from tests.brain.test_mcp_server import LOCAL, open_stack, parse


def rows(n, domain="business/mhb"):
    return [{"drive_id": f"d{i}", "title": f"Note {i}", "type": "note", "domain": domain, "status": None, "summary": "word " * 60,
             "tags": ["x"], "path": f"p/{i}.md", "web_url": "https://d", "modified_time": "2026-11-01T00:00:00Z", "score": 0.5 - i / 1000,
             "superseded": False} for i in range(n)]  # fmt: skip


def test_search_pages_stay_in_budget_and_never_error():
    all_rows = rows(60)
    hits, more = budget.search(all_rows, 0)
    assert hits and estimate_tokens(hits) <= budget.SEARCH_TOKENS + 50
    assert more == f"{60 - len(hits)} more; call with offset={len(hits)}"
    assert (
        set(hits[0]) <= {"drive_id", "title", "type", "domain", "summary", "score"}
        and "web_url" not in hits[0]
    )
    seen, offset = [], 0
    while True:
        hits, more = budget.search(all_rows, offset)
        seen += [h["drive_id"] for h in hits]
        if not more:
            break
        offset += len(hits)
    assert seen == [r["drive_id"] for r in all_rows]
    assert budget.search(all_rows, 500) == ([], None) and len(budget.search(rows(1), 0, 1)[0]) == 1


def test_neighbors_cut_nodes_and_their_edges():
    found = {"nodes": [{"id": f"n{i}", "title": "t" * 100, "summary": "s" * 500, "kind": "Note"} for i in range(50)],
             "edges": [{"from": "n0", "to": f"n{i}", "type": "LINKS_TO"} for i in range(1, 50)]}  # fmt: skip
    out = budget.neighbors(found)
    ids = {n["id"] for n in out["nodes"]}
    assert out["more"] == f"{50 - len(ids)} more not shown" and all(
        e["to"] in ids for e in out["edges"]
    )
    assert (
        estimate_tokens(out["nodes"]) <= budget.NEIGHBOR_TOKENS + 40
        and "summary" not in out["nodes"][0]
    )


DOC = (
    "---\ntype: note\n---\n# Title\n"
    + "intro " * 400
    + "\n## Plan\nstep one\n```\n## not a heading\n```\n### Detail\nmore\n## Other\nlast\n"
)


def test_read_gives_a_preview_one_section_or_paged_full_text():
    p = budget.read(DOC, None, False, 0)
    assert (
        p["view"] == "preview"
        and p["content"].startswith("---\ntype: note")
        and len(p["content"].split()) < 170
    )
    assert p["headings"] == ["# Title", "## Plan", "### Detail", "## Other"] and p[
        "more"
    ].startswith("preview only")
    s = budget.read(DOC, "plan", False, 0)
    assert (
        s["content"].startswith("## Plan")
        and "### Detail" in s["content"]
        and "## Other" not in s["content"]
        and s["more"] is None
    )
    assert budget.read(DOC, "nope", False, 0)["content"] == ""
    text, offset, got = DOC * 5, 0, ""
    while True:
        part = budget.read(text, None, True, offset)
        assert len(part["content"]) <= budget.READ_CHARS
        got += part["content"]
        if not part["more"]:
            break
        offset = int(part["more"].rsplit("=", 1)[1])
    assert got == text
    short = budget.read("just a line", None, False, 0)
    assert short["content"] == "just a line" and short["more"] is None


def test_usage_log_follow_through_privacy_retention_and_doctor(tmp_path):
    now = {"t": 1_800_000_000.0}
    path = str(tmp_path / "u" / "brain-usage.db")
    log = UsageLog(path, clock=lambda: now["t"])
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    hit = {
        "drive_id": "d1",
        "domain": "business/mhb",
        "title": "SECRET TITLE",
        "summary": "SECRET SUMMARY",
    }
    log.record(
        "a",
        "search_notes",
        {"query": "pricing plan"},
        {"results": [hit, {"drive_id": "d2", "domain": "x"}]},
    )
    log.record("a", "read_note", {"drive_id": "d1"}, {"content": "SECRET BODY"})
    log.record(
        "a",
        "search_notes",
        {"query": "my prayers"},
        {"results": [{"drive_id": "q1", "domain": "personal/deen"}]},
    )
    log.record(
        "a", "search_notes", {"query": "late"}, {"results": [{"drive_id": "d9", "domain": "x"}]}
    )
    for _ in range(3):
        log.record("a", "list_tags", {}, {"tags": []})
    log.record("a", "read_note", {"drive_id": "d9"}, {})  # too late: not a follow-up
    dump = json.dumps(
        [
            list(map(list, log.db.execute(f"SELECT * FROM {t}")))
            for t in ("calls", "searches", "reads")
        ]
    )
    assert "SECRET" not in dump and "pricing plan" in dump and "my prayers" not in dump
    d = doctor.report(path, 7, clock=lambda: now["t"])
    assert d["searches"] == 3 and d["search_then_read_rate"] == 0.33
    assert d["tokens_per_call"]["search_notes"]["calls"] == 3 and d["calls_per_agent_per_day"] == {
        "a": 8.0
    }
    assert {"drive_id": "d2", "retrieved": 1} in d[
        "retrieved_never_read"
    ] and "search_then_read" not in doctor.table(d)
    log.forget("d1")
    left = json.dumps(
        [list(map(list, log.db.execute(f"SELECT * FROM {t}"))) for t in ("searches", "reads")]
    )
    assert '"d1"' not in left and "pricing plan" not in left
    now["t"] += 91 * 86400
    log.prune()
    assert doctor.report(path, 90, clock=lambda: now["t"])["note"] == "no data yet"
    assert doctor.report(str(tmp_path / "none.db"))["log"] == "absent"
    assert "no data yet" in doctor.table(doctor.report(str(tmp_path / "none.db")))


async def test_a_restricted_hit_on_a_later_page_keeps_the_query_out_of_the_log(tmp_path):
    notes = [
        N(f"b{i:02d}", f"Budget item {i}", "business/x", summary="plan " * 40) for i in range(30)
    ]
    notes.append(N("zz", "Budget private plan", "personal/deen", summary="plan"))
    db = str(tmp_path / "usage.db")
    async with open_stack(tmp_path, notes=notes, budgets=True, usage_log=True, usage_db=db) as st:
        tok = await st.agent("alice", "local", LOCAL)
        async with st.session(tok) as s:
            first = parse(
                await s.call_tool("search_notes", {"query": "plan", "budget_tokens": 100})
            )
            assert "more" in first and all(h["domain"] != "personal/deen" for h in first["results"])
            parse(
                await s.call_tool("search_notes", {"query": "item 1"})
            )  # nothing restricted: kept as before
    kept = [r[0] for r in sqlite3.connect(db).execute("SELECT query FROM searches ORDER BY id")]
    assert kept == ["", "item 1"]


def test_the_heading_list_is_inside_the_read_cap_and_says_how_many_are_left():
    text = "".join(
        f"## Section number {i} " + "x" * 60 + "\n" + "word " * 200 + "\n" for i in range(100)
    )
    for shown in (budget.read(text, None, False, 0), budget.read(text, None, True, 0)):
        assert (
            estimate_tokens(shown["content"]) + estimate_tokens(shown["headings"])
            <= budget.READ_TOKENS
        )
        assert shown["headings"][-1].endswith(
            "more headings, call with section=<heading> or offset="
        )
        assert shown["content"]
    first = budget.read(text, None, True, 0)
    nxt = int(first["more"].rsplit("=", 1)[1])
    assert (
        first["content"] + budget.read(text, None, True, nxt)["content"]
        == text[: nxt + len(budget.read(text, None, True, nxt)["content"])]
    )


def test_the_read_note_description_says_what_a_capped_read_returns():
    said = REGISTRY["read_note"].description
    assert all(w in said for w in ("preview", "section=", "full=true", "offset="))
