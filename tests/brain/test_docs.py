"""Google Docs as notes (TASK-028): export -> parse in memory -> pointers only."""

from __future__ import annotations

from brain.docs import EXPORT_CAP, GOOGLE_DOC_MIME, normalize_export
from tests.brain.mcp_fakes import N
from tests.brain.test_indexer import env  # noqa: F401  (re-export fixture)
from tests.brain.test_mcp_server import LOCAL, Stack, parse, stacked

SECRET = "UNIQUE-BODY-SENTENCE-9137"
DOC = (
    "type: project\n\ntags: [atlas, plan]\n\nsummary: A planning doc\n\n---\n\n"
    f"# Plan\n\n{SECRET} depends on \\[\\[Acme\\]\\] and \\[\\[Kareem|K\\]\\]; see \\[\\[Acme\\]\\] again.\n"
)


def test_normalize_export_unescapes_and_rebuilds_the_header():
    out = normalize_export(DOC)
    assert out.startswith("---\ntype: project\ntags: [atlas, plan]\nsummary: A planning doc\n---\n")
    assert "[[Acme]]" in out and "\\[" not in out
    assert (
        normalize_export("---\ntype: x\n---\nbody") == "---\ntype: x\n---\nbody"
    )  # real frontmatter kept
    plain = "Just a doc\n\nwith [[Link]] and Title: not a header"
    assert normalize_export(plain) == plain  # first paragraph isn't a header: untouched
    assert normalize_export("﻿visibility: private\n\nsecret").startswith(
        "---\nvisibility: private\n---"
    )
    assert normalize_export("type: person\n* * *\nbody").endswith(
        "---\nbody"
    )  # a closing rule is consumed
    assert normalize_export("a \\_b\\_ \\# c") == "a _b_ # c"


async def test_a_doc_is_indexed_from_its_export_and_nothing_is_stored(env):  # noqa: F811
    d, g = env.drive, env.graph
    d.add_folder("Personal", env.root)
    personal = next(f for f in await d.list_children(env.root) if f.name == "Personal").drive_id
    deen = d.add_folder("Deen", personal)
    doc = d.add_doc("Quran plan", DOC, deen)
    d.add_file("Acme.md", "x", env.root)
    run = await env.idx.bootstrap()
    n = g.by_title("Quran plan")  # the title is the Doc's name
    assert (n.type, n.tags, n.summary) == ("project", ["atlas", "plan"], "A planning doc")
    assert n.domain == "personal/deen" and n.metadata_only is False
    assert {(link.target, link.count) for link in n.links} == {("Acme", 2), ("Kareem", 1)}
    assert d.exports == [(doc, "text/markdown")] and d.calls.get("download", 0) == 1  # only Acme.md
    assert run.errors == 0
    # pointers only: the body text appears nowhere the indexer wrote (graph objects, indexer state)
    stored = repr(g.notes) + repr(g.folders)
    rows = (
        await env.state.db.execute_fetchall("SELECT * FROM files")
        if hasattr(env.state, "db")
        else []
    )
    assert SECRET not in stored and SECRET not in repr(rows)
    assert n.summary != "" and SECRET not in n.summary


async def test_markdown_not_offered_falls_back_to_plain_text(env):  # noqa: F811
    d, g = env.drive, env.graph
    doc = d.add_doc("Old doc", "[[Alpha]] link", env.root, markdown_export=False)
    await env.idx.bootstrap()
    assert d.exports == [(doc, "text/markdown"), (doc, "text/plain")]
    assert [link.target for link in g.by_title("Old doc").links] == ["Alpha"]


async def test_too_large_export_is_metadata_only(env):  # noqa: F811
    d, g = env.drive, env.graph
    d.add_doc("Huge", "[[Link]] " + "x" * (EXPORT_CAP + 10), env.root)
    d.add_file("Small.md", "ok", env.root)
    run = await env.idx.bootstrap()
    n = g.by_title("Huge")
    assert n.metadata_only and n.links == [] and n.summary == "" and run.errors == 0
    assert g.by_title("Small").metadata_only is False


async def test_private_folder_and_private_header_are_never_indexed(env):  # noqa: F811
    d, g = env.drive, env.graph
    priv = d.add_folder("_Private", env.root)
    diary = d.add_doc("Diary", "[[Secret]] entry", priv)
    open_doc = d.add_doc("Open", "visibility: private\n\nhidden", env.root)
    d.add_doc("Fine", "hello", env.root)
    await env.idx.bootstrap()
    assert g.titles() == {"Fine"}
    assert open_doc not in g.notes
    # a Doc that becomes private later is removed again
    d.edit(open_doc, "hello now public")
    await env.idx.poll_once()
    assert "Open" in g.titles()
    d.edit(open_doc, "visibility: private\n\nback again")
    await env.idx.poll_once()
    assert "Open" not in g.titles()
    # the Diary under _Private was never even exported
    assert diary not in {fid for fid, _ in d.exports}


async def test_doc_changes_are_detected_by_modified_time_and_reexported(env):  # noqa: F811
    d, g = env.drive, env.graph
    doc = d.add_doc("Living doc", "[[One]]", env.root)
    await env.idx.bootstrap()
    await env.idx.poll_once()
    assert len(d.exports) == 1  # unchanged: no second export
    d.edit(doc, "[[Two]]")
    await env.idx.poll_once()
    assert len(d.exports) == 2
    assert [link.target for link in g.by_title("Living doc").links] == ["Two"]


async def test_export_failures_retryable_retried_permanent_recorded(env):  # noqa: F811
    d, g = env.drive, env.graph
    d.add_doc("Flaky", "[[A]]", env.root)
    d.fail_next("export", 503, "backendError", times=1)
    run = await env.idx.bootstrap()
    assert "Flaky" in g.titles() and run.errors == 0 and env.sleep.delays  # retried with backoff
    d.add_doc("Locked", "x", env.root)
    d.fail_next("export", 404, "notFound", times=1)  # the new doc's export; a 404 has no fallback
    d.touch(next(k for k, (f, _) in g.notes.items() if f.name == "Flaky"))
    run = await env.idx.poll_once()
    assert g.titles() == {"Flaky"} and run.errors == 1  # TASK-231: unreadable = not indexed
    assert [f["kind"] for f in await env.state.findings()] == ["schema"]


async def test_other_native_files_stay_metadata_only_and_are_not_exported(env):  # noqa: F811
    d, g = env.drive, env.graph
    d.add_native("Budget", env.root, "application/vnd.google-apps.spreadsheet")
    await env.idx.bootstrap()
    assert g.by_title("Budget").metadata_only and d.exports == []


# ------------------------------------------------------------------------------- read_note on a Doc
def doc_note(drive_id: str, **kw) -> N:
    return N(
        drive_id,
        "A Doc",
        "business/mhb",
        summary="doc",
        path="Business/MHB/A Doc",
        mime_type=GOOGLE_DOC_MIME,
        **kw,
    )


@stacked()
async def test_read_note_streams_a_docs_export_with_the_same_envelope_and_rules(st: Stack):
    st.reader.notes["d1"] = doc_note("d1")
    st.reader.notes["d2"] = doc_note("d2")
    st.reader.notes["d3"] = doc_note("d3")
    st.reader.notes["d4"] = doc_note("d4")
    st.reader.notes["d5"] = N(
        "d5", "Sheet", "business/mhb", mime_type="application/vnd.google-apps.spreadsheet"
    )
    st.source.texts.update({k: "" for k in ("d1", "d2", "d3", "d4", "d5")})
    st.source.docs.update(
        {
            "d1": (f"type: note\n\nBody with \\[\\[Link\\]\\] {SECRET}", "plain"),
            "d2": (None, f"plain fallback {SECRET}"),  # markdown not offered
            "d3": ("x" * 1_000_001, "x"),  # too large
            "d4": ("visibility: private\n\nsecret", "x"),  # became private since the last index run
        }
    )
    tok = await st.agent("alice", "local", LOCAL)
    async with st.session(tok) as s:
        res = parse(await s.call_tool("read_note", {"drive_id": "d1"}))
        assert (
            res["trust"] == "untrusted_peer_content"
            and "[[Link]]" in res["content"]
            and SECRET in res["content"]
        )
        assert st.source.exports[-1] == ("d1", "text/markdown") and st.source.downloads == 0
        res = parse(await s.call_tool("read_note", {"drive_id": "d2"}))
        assert "plain fallback" in res["content"] and ("d2", "text/plain") in st.source.exports
        assert (await s.call_tool("read_note", {"drive_id": "d3"})).is_error  # 413
        assert (await s.call_tool("read_note", {"drive_id": "d4"})).is_error  # live private recheck
        assert (await s.call_tool("read_note", {"drive_id": "d5"})).is_error  # a Sheet: no text
        st.source.parents["d1"] = ["somewhere-else"]  # moved since the index: fail closed
        assert (await s.call_tool("read_note", {"drive_id": "d1"})).is_error
    # a caller without brain:read_content can't read Docs either
    nocontent = await st.agent("bob", "local", ["brain:read", "hub:read"])
    async with st.session(nocontent) as s:
        assert (await s.call_tool("read_note", {"drive_id": "d2"})).is_error


PRIVATE_SHAPES = {
    "unknown-key-first": "type: note\n\nauthor: me\n\nvisibility: private\n\nsecret body",
    "title-first": "# My Doc\n\nvisibility: private\n\nsecret body",
    "bold": "**visibility:** private\n\nsecret body",
    "bold-escaped": "\\*\\*Visibility:\\*\\* Private\n\nsecret body",
    "unknown-first-no-known": "author: me\n\nVISIBILITY : PRIVATE\n\nsecret body",
    "after-blank-lines": "\n\n\ndate: 2026-01-01\n\ntags: [a]\n\nvisibility:   private\n",
}


async def test_private_flag_in_any_header_shape_is_never_indexed(env):  # noqa: F811
    d, g = env.drive, env.graph
    ids = {name: d.add_doc(f"Doc {name}", body, env.root) for name, body in PRIVATE_SHAPES.items()}
    d.add_doc("Public", "# Title\n\nvisibility is a word in prose, not private flag", env.root)
    await env.idx.bootstrap()
    assert g.titles() == {"Public"}, g.titles()
    assert not (set(ids.values()) & set(g.notes))


def test_unknown_header_keys_and_a_leading_title_still_form_the_header():
    out = normalize_export("# T\n\nauthor: me\n\ntype: project\n\nrelations: x\n\n---\n\nBody")
    assert out.startswith("---\nauthor: me\ntype: project\nrelations: x\n---\n# T")
    assert (
        normalize_export("author: me\n\nhello") == "author: me\n\nhello"
    )  # no known key: untouched


async def test_google_export_size_limit_403_is_metadata_only_not_an_error(env):  # noqa: F811
    d, g = env.drive, env.graph
    d.add_doc("Giant", "[[Link]] body", env.root)
    d.fail_next("export", 403, "exportSizeLimitExceeded", times=2)
    run = await env.idx.bootstrap()
    n = g.by_title("Giant")
    assert n.metadata_only and run.errors == 0 and n.parse_error is None


@stacked()
async def test_read_note_on_a_doc_with_a_private_flag_in_any_shape_is_refused(st: Stack):
    keys = list(PRIVATE_SHAPES)
    for i, k in enumerate(keys):
        st.reader.notes[f"p{i}"] = doc_note(f"p{i}")
        st.source.texts[f"p{i}"] = ""
        st.source.docs[f"p{i}"] = (PRIVATE_SHAPES[k], "x")
    st.reader.notes["ok"] = doc_note("ok")
    st.source.texts["ok"] = ""
    st.source.docs["ok"] = ("# Title\n\nfine", "x")
    tok = await st.agent("alice", "local", LOCAL)
    async with st.session(tok) as s:
        for i in range(len(keys)):
            res = await s.call_tool("read_note", {"drive_id": f"p{i}"})
            assert res.is_error, keys[i]
        assert not (await s.call_tool("read_note", {"drive_id": "ok"})).is_error


async def test_docs_are_embedded_from_pointer_fields_only_and_a_private_doc_never_is():
    from brain.drive import FakeDrive
    from brain.embed import EmbedStage, FakeEmbedder
    from brain.indexer import Indexer, IndexerState
    from tests.brain.test_embed import MemStore
    from tests.brain.test_indexer import FakeGraph

    drive = FakeDrive()
    root = drive.add_folder("Brain")
    marker = "ZZDOCBODY-secret-roadmap"
    drive.add_doc(
        "Roadmap",
        f"type: project\n\ntags: [plan]\n\nsummary: Explicit doc summary\n\n---\n\n{marker} more body",
        root,
    )
    drive.add_doc("Auto", f"{marker} auto summary comes from the body", root)
    drive.add_doc("Hidden", "**visibility:** private\n\nhidden-title-body", root)
    store, emb = MemStore(), FakeEmbedder(dims=8)

    class Sink(FakeGraph):
        async def upsert_note(self, file, note):
            await super().upsert_note(file, note)
            store.add(
                file.drive_id,
                note.title,
                note.tags,
                note.summary,
                note.summary_source,
                note.aliases,
            )

    sink = Sink()
    idx = Indexer(
        drive, sink, await IndexerState.open(":memory:"), root, embed=EmbedStage(store, emb)
    )
    await idx.bootstrap()
    sent = " || ".join(emb.inputs)
    assert (
        "Roadmap" in sent and "plan" in sent and "Explicit doc summary" in sent and "Auto" in sent
    )
    assert marker not in sent and "auto summary comes" not in sent  # no body, even from a Doc
    assert (
        "Hidden" not in sent and "hidden-title-body" not in sent
    )  # a private Doc is never embedded
    assert {n["title"] for n in store.notes.values() if n["embedding"]} == {"Roadmap", "Auto"}


async def test_network_and_personal_deen_folders_get_their_domains(env):  # noqa: F811
    d, g = env.drive, env.graph
    network = d.add_folder("Network", env.root)
    people, orgs = d.add_folder("People", network), d.add_folder("Organizations", network)
    d.add_file("Ayman.md", "---\ntype: person\n---\nAyman", people)
    d.add_file("Acme Corp.md", "---\ntype: company\n---\nAcme", orgs)
    personal = d.add_folder("Personal", env.root)
    deen = d.add_folder("Deen", personal)
    lib = d.add_folder("Deen Knowledge Library", deen)
    d.add_file("00-INDEX.md", "Index of the Deen library", lib)
    d.add_file("Journal.md", "journal", personal)
    await env.idx.bootstrap()
    assert g.by_title("Ayman").domain == "network/people"
    assert g.by_title("Acme Corp").domain == "network/organizations"
    assert (
        g.by_title("00-INDEX").domain == "personal/deen"
    )  # 2 levels: Personal/Deen/Deen Knowledge Library -> personal/deen
    assert g.by_title("Journal").domain == "personal"
