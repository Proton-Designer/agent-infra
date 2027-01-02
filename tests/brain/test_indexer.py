import errno

import pytest
from neo4j.exceptions import CypherSyntaxError, ServiceUnavailable

from brain.drive import AuthExpired, DriveError, FakeDrive
from brain.indexer import MAX_ATTEMPTS, Health, Indexer, IndexerError, error_source, safe_error
from brain.state import IndexerState
from tests.brain.fakes import FakeGraph


class Recorder:
    def __init__(self):
        self.delays: list[float] = []

    async def __call__(self, d: float) -> None:
        self.delays.append(d)


class Events:
    """Records what the indexer would post to #brain-updates: (created, updated, deleted)."""

    def __init__(self):
        self.items: list[tuple[int, int, int]] = []

    async def batch_summary(self, created, updated, deleted):
        self.items.append((created, updated, deleted))


@pytest.fixture
async def env():
    drive = FakeDrive()
    root = drive.add_folder("Brain")
    graph, sleep, events = FakeGraph(), Recorder(), Events()
    state = await IndexerState.open(":memory:")
    idx = Indexer(drive, graph, state, root, sleep=sleep, events=events)
    yield type(
        "Env",
        (),
        {
            "drive": drive,
            "root": root,
            "graph": graph,
            "state": state,
            "idx": idx,
            "sleep": sleep,
            "events": events,
        },
    )
    await state.close()


NOTE = "---\ntype: project\n---\nHello [[Other]]."


async def test_bootstrap_crawl_paths_domains_and_filters(env):
    d, root = env.drive, env.root
    biz = d.add_folder("Business", root)
    mhb = d.add_folder("MyHomeBase", biz)
    deep = d.add_folder("Clients", mhb)
    d.add_file("Top.md", "root note", root)
    d.add_file("Plan.md", NOTE, mhb)
    d.add_file("Acme.md", "deep", deep)
    d.add_file("pic.png", b"\x89PNG", mhb)  # not a note
    d.add_native("Budget", mhb, "application/vnd.google-apps.spreadsheet")
    inbox = d.add_folder("_Inbox", root)
    d.add_file("Scratch.md", "s", inbox)
    run = await env.idx.bootstrap()
    g = env.graph
    assert g.titles() == {"Top", "Plan", "Acme", "Budget", "Scratch"}
    assert g.by_title("Top").domain == "inbox"
    assert (
        g.by_title("Plan").domain == "business/myhomebase" and g.by_title("Plan").type == "project"
    )
    assert g.by_title("Acme").domain == "business/myhomebase"  # capped at two levels
    assert g.by_title("Scratch").domain == "system:inbox"
    budget = g.by_title("Budget")
    assert budget.metadata_only and budget.links == []
    file, _ = next(v for v in g.notes.values() if v[1].title == "Plan")
    assert file.path == "Business/MyHomeBase/Plan.md" and file.folder_id == mhb
    assert g.folders[mhb] == ("MyHomeBase", "Business/MyHomeBase", biz)
    assert g.folders[root] == ("Brain", "", None)
    assert run.kind == "bootstrap" and run.changes >= 5 and run.errors == 0
    assert g.runs == [run] and run.finished_at
    assert ("schema", "") in g.log
    assert await env.state.get("page_token") is not None and env.idx.health.healthy()


async def test_start_token_is_taken_before_the_crawl(env):
    d = env.drive
    d.add_file("A.md", "a", env.root)
    created = []

    def mid_crawl(folder_id):  # a note appears while the crawl is running
        if not created:
            created.append(d.add_file("Late.md", "late", env.root))

    d.on_list_children = mid_crawl
    await env.idx.bootstrap()
    d.on_list_children = None
    # the crawl may or may not have seen it, but the next poll must deliver it either way
    await env.idx.poll_once()
    assert "Late" in env.graph.titles()


async def test_poll_create_edit_and_md5_skip(env):
    d, g = env.drive, env.graph
    a = d.add_file("A.md", "v1 [[B]]", env.root)
    await env.idx.bootstrap()
    n = g.upserts()
    # nothing changed: nothing happens
    run = await env.idx.poll_once()
    assert run and run.changes == 0 and g.upserts() == n
    # metadata-only change (modifiedTime moves, md5 same): no download, no upsert
    d.touch(a)
    before = d.calls.get("download", 0)
    await env.idx.poll_once()
    assert d.calls.get("download", 0) == before and g.upserts() == n
    # real edit
    d.edit(a, "v2 [[C]]")
    await env.idx.poll_once()
    assert [link.target for link in g.by_title("A").links] == ["C"] and g.upserts() == n + 1
    # new note
    d.add_file("New.md", "n", env.root)
    await env.idx.poll_once()
    assert "New" in g.titles()
    assert env.events.items[-1] == (1, 0, 0)  # the New note, counted
    assert (0, 1, 0) in env.events.items  # the edit of A


async def test_rename_file_changes_title_without_content_change(env):
    d, g = env.drive, env.graph
    a = d.add_file("Old name.md", "same", env.root)
    await env.idx.bootstrap()
    d.rename(a, "New name.md")
    await env.idx.poll_once()
    assert g.titles() == {"New name"} and len(g.notes) == 1


async def test_trash_remove_and_move_out_delete_the_note(env):
    d, g = env.drive, env.graph
    a = d.add_file("A.md", "a", env.root)
    b = d.add_file("B.md", "b", env.root)
    c = d.add_file("C.md", "c", env.root)
    outside = d.add_folder("Elsewhere")  # in My Drive, not in the brain
    await env.idx.bootstrap()
    d.trash(a)
    d.remove(b)
    d.move(c, outside)
    run = await env.idx.poll_once()
    assert g.titles() == set() and run and run.changes == 3
    assert {k for k, _ in g.log if k == "delete"} == {"delete"}
    # moving it back in re-indexes it
    d.move(c, env.root)
    await env.idx.poll_once()
    assert g.titles() == {"C"}


async def test_file_no_longer_markdown_is_forgotten(env):
    d, g = env.drive, env.graph
    a = d.add_file("A.md", "a", env.root)
    await env.idx.bootstrap()
    d.rename(a, "A.txt")
    await env.idx.poll_once()
    assert g.titles() == set()


async def test_rename_folder_updates_paths_domains_and_folder_nodes(env):
    d, g = env.drive, env.graph
    biz = d.add_folder("Business", env.root)
    sub = d.add_folder("Old", biz)
    d.add_file("N.md", "n", sub)
    await env.idx.bootstrap()
    assert g.by_title("N").domain == "business/old"
    d.rename(sub, "New")
    d.add_file("Other.md", "o", env.root)  # unrelated change in the same batch
    await env.idx.poll_once()
    assert g.by_title("N").domain == "business/new"
    file, _ = next(v for v in g.notes.values() if v[1].title == "N")
    assert file.path == "Business/New/N.md"
    assert g.folders[sub][:2] == ("New", "Business/New")
    # renaming the area folder changes every descendant's domain
    d.rename(biz, "Work")
    await env.idx.poll_once()
    assert g.by_title("N").domain == "work/new" and g.folders[sub][1] == "Work/New"


async def test_move_folder_out_and_in(env):
    d, g = env.drive, env.graph
    area = d.add_folder("Area", env.root)
    inner = d.add_folder("Inner", area)
    d.add_file("N.md", "n", inner)
    d.add_file("M.md", "m", area)
    outside = d.add_folder("Elsewhere")
    await env.idx.bootstrap()
    assert g.titles() == {"N", "M"}
    d.move(area, outside)  # whole subtree leaves the brain
    await env.idx.poll_once()
    assert g.titles() == set() and area not in g.folders and inner not in g.folders
    assert env.idx.folders.keys() == {env.root}
    d.move(area, env.root)  # and comes back
    await env.idx.poll_once()
    assert g.titles() == {"N", "M"} and inner in g.folders


async def test_folder_trashed_removes_its_notes(env):
    d, g = env.drive, env.graph
    area = d.add_folder("Area", env.root)
    d.add_file("N.md", "n", area)
    await env.idx.bootstrap()
    d.trash(area)
    await env.idx.poll_once()
    assert g.titles() == set() and area not in g.folders


async def test_new_nested_folder_and_file_in_one_batch(env):
    d, g = env.drive, env.graph
    await env.idx.bootstrap()
    a = d.add_folder("A", env.root)
    b = d.add_folder("B", a)
    d.add_file("Deep.md", "d", b)
    await env.idx.poll_once()
    file, note = next(iter(g.notes.values()))
    assert file.path == "A/B/Deep.md" and note.domain == "a/b"


async def test_unknown_parent_is_resolved_through_files_get(env):
    d, g = env.drive, env.graph
    area = d.add_folder("Area", env.root)
    await env.idx.bootstrap()
    # lose the cache (e.g. state wiped but token kept): the walk asks Drive about the parent
    env.idx.folders.pop(area)
    d.add_file("N.md", "n", area)
    await env.idx.poll_once()
    assert g.titles() == {"N"} and area in env.idx.folders
    # a file in a folder that is outside the brain is ignored (and the lookup is cached)
    elsewhere = d.add_folder("Elsewhere")
    d.add_file("Nope.md", "x", elsewhere)
    d.add_file("Nope2.md", "x", elsewhere)
    gets = d.calls["get_file"]
    await env.idx.poll_once()
    assert "Nope" not in g.titles() and d.calls["get_file"] - gets == 1


async def test_duplicate_titles_both_indexed_with_a_warning(env):
    d, g = env.drive, env.graph
    sub = d.add_folder("Sub", env.root)
    d.add_file("Same.md", "one", env.root)
    d.add_file("same.md", "two", sub)  # case-insensitive duplicate
    run = await env.idx.bootstrap()
    assert len(g.notes) == 2
    assert len(run.warnings) == 1 and run.warnings[0].startswith(
        "duplicate_title: id"
    )  # ids, never titles


async def test_google_native_doc_change_detected_by_modified_time(env):
    d, g = env.drive, env.graph
    doc = d.add_native("Notes doc", env.root)
    await env.idx.bootstrap()
    n = g.upserts()
    await env.idx.poll_once()
    assert g.upserts() == n
    d.touch(doc)
    await env.idx.poll_once()
    assert g.upserts() == n + 1 and d.calls.get("download", 0) == 0


async def test_parse_error_never_blocks_the_batch(env):
    d, g = env.drive, env.graph
    d.add_file("Broken.md", "---\ntype: [oops\n---\nbody [[L]]", env.root)
    d.add_file("Good.md", "good", env.root)
    run = await env.idx.bootstrap()
    assert g.titles() == {"Broken", "Good"} and run.errors == 1
    assert g.by_title("Broken").parse_error and g.by_title("Good").parse_error is None


async def test_nonretryable_download_failure_is_recorded_not_fatal(env):
    d, g = env.drive, env.graph
    d.add_file("Locked.md", "x", env.root)
    d.add_file("Fine.md", "y", env.root)
    d.fail_next("download", 403, "insufficientPermissions")
    run = await env.idx.bootstrap()
    # TASK-231: the one that could not be read is not indexed; the run goes on and records it by id
    assert len(g.titles()) == 1 and run.errors == 1
    (finding,) = await env.state.findings()
    assert finding["note"] not in g.notes and "403" in finding["reason"]


async def test_oversize_note_is_metadata_only_without_download(env):
    d, g = env.drive, env.graph
    d.add_file("Huge.md", "x" * 1_000_001, env.root)
    await env.idx.bootstrap()
    assert g.by_title("Huge").metadata_only
    assert d.download_ranges == [16 * 1024]  # only the head is fetched, to check the flag


# ---------------------------------------------------------------------------- the token rule
async def test_token_persisted_only_after_the_batch_commits(env):
    d, g = env.drive, env.graph
    a = d.add_file("A.md", "a", env.root)
    await env.idx.bootstrap()
    token = await env.state.get("page_token")
    d.edit(a, "a2")
    d.add_file("B.md", "b", env.root)
    g.fail_upserts = 1  # the graph dies mid-batch
    with pytest.raises(RuntimeError):
        await env.idx.poll_once()
    assert await env.state.get("page_token") == token  # not advanced
    # the next poll replays the batch and now commits
    await env.idx.poll_once()
    assert await env.state.get("page_token") != token and g.titles() == {"A", "B"}
    assert [link.target for link in g.by_title("A").links] == []  # replay was idempotent


async def test_failed_batch_keeps_health_red_and_loop_survives(env):
    d, g = env.drive, env.graph
    await env.idx.bootstrap()
    d.add_file("A.md", "a", env.root)
    g.fail_upserts = 1

    import asyncio

    stop = asyncio.Event()
    calls = {"n": 0}

    async def sleep(delay):
        calls["n"] += 1
        if calls["n"] >= 2:
            stop.set()

    env.idx.sleep = sleep
    await env.idx.run_forever(stop)
    assert "A" in g.titles()  # second iteration succeeded after the first failed
    assert env.idx.health.last_error is None and env.idx.health.healthy()


# ---------------------------------------------------------------------------- backoff
async def test_backoff_on_429_then_success(env):
    d = env.drive
    d.add_file("A.md", "a", env.root)
    d.fail_next("list_children", 429, times=3)
    await env.idx.bootstrap()
    assert env.sleep.delays == [1.0, 2.0, 4.0]
    assert env.graph.titles() == {"A"}


async def test_backoff_honours_retry_after_and_rate_limit_403(env):
    d = env.drive
    d.add_file("A.md", "a", env.root)
    d.fail_next("download", 403, "userRateLimitExceeded", retry_after=30)
    d.fail_next("get_start_page_token", 503)
    await env.idx.bootstrap()
    assert env.sleep.delays == [1.0, 30.0]


async def test_backoff_gives_up_and_leaves_the_token(env):
    d = env.drive
    await env.idx.bootstrap()
    token = await env.state.get("page_token")
    d.fail_next("list_changes", 500, times=MAX_ATTEMPTS + 5)
    with pytest.raises(DriveError):
        await env.idx.poll_once()
    assert len(env.sleep.delays) == MAX_ATTEMPTS - 1
    assert env.sleep.delays[-1] == 16.0 and await env.state.get("page_token") == token


async def test_nonretryable_error_is_not_retried(env):
    d = env.drive
    d.fail_next("get_start_page_token", 401)
    with pytest.raises(DriveError):
        await env.idx.bootstrap()
    assert env.sleep.delays == []


async def test_backoff_is_capped(env):
    d = env.drive
    d.fail_next("get_start_page_token", 429, times=MAX_ATTEMPTS - 1, retry_after=500)
    await env.idx.bootstrap()
    assert max(env.sleep.delays) == 60.0


# ---------------------------------------------------------------------------- recovery
async def test_invalid_page_token_triggers_full_rebuild(env):
    d, g = env.drive, env.graph
    d.add_file("A.md", "a", env.root)
    await env.idx.bootstrap()
    d.add_file("B.md", "b", env.root)
    d.invalidate_tokens()
    run = await env.idx.poll_once()
    assert run and run.kind == "bootstrap"
    assert ("clear_all", "") in g.log and g.titles() == {"A", "B"}
    await env.idx.poll_once()  # and polling continues from the new token
    assert g.titles() == {"A", "B"}


async def test_first_poll_without_a_token_bootstraps(env):
    env.drive.add_file("A.md", "a", env.root)
    run = await env.idx.poll_once()
    assert run and run.kind == "bootstrap" and env.graph.titles() == {"A"}


async def test_rebuild_drops_the_graph_and_state(env):
    d, g = env.drive, env.graph
    d.add_file("A.md", "a", env.root)
    await env.idx.bootstrap()
    g.notes["ghost"] = (g.notes[next(iter(g.notes))][0], g.by_title("A"))  # a stray node
    await env.idx.bootstrap(rebuild=True)
    assert "ghost" not in g.notes and g.titles() == {"A"}


async def test_bootstrap_forgets_notes_that_vanished_while_state_was_stale(env):
    d, g = env.drive, env.graph
    a = d.add_file("A.md", "a", env.root)
    d.add_file("B.md", "b", env.root)
    await env.idx.bootstrap()
    d.remove(a)
    await env.idx.bootstrap()  # e.g. token lost, state kept
    assert g.titles() == {"B"}


async def test_restart_restores_folder_cache_and_root_change_resets(env):
    d = env.drive
    area = d.add_folder("Area", env.root)
    d.add_file("N.md", "n", area)
    await env.idx.bootstrap()
    other = Indexer(d, env.graph, env.state, env.root, sleep=env.sleep)
    await other.load()
    assert set(other.folders) == {env.root, area}
    moved = Indexer(d, env.graph, env.state, area, sleep=env.sleep)  # brain root changed
    await moved.load()
    assert await env.state.get("page_token") is None and set(moved.folders) == set()


async def test_missing_or_non_folder_root_is_a_clear_error(env):
    d = env.drive
    f = d.add_file("A.md", "a", env.root)
    bad = Indexer(d, env.graph, env.state, f, sleep=env.sleep)
    with pytest.raises(IndexerError):
        await bad.bootstrap()
    gone = Indexer(d, env.graph, env.state, "nope", sleep=env.sleep)
    with pytest.raises(IndexerError):
        await gone.bootstrap()


async def test_many_pages_of_changes(env):
    d, g = env.drive, env.graph
    d.page_size = 3
    await env.idx.bootstrap()
    for i in range(10):
        d.add_file(f"N{i}.md", f"c{i}", env.root)
    await env.idx.poll_once()
    assert len(g.notes) == 10


# ---------------------------------------------------------------------------- health
def test_health_goes_red_after_five_minutes():
    t = {"now": 1000.0}
    h = Health(clock=lambda: t["now"])
    assert not h.healthy()  # never succeeded yet
    h.ok_now()
    assert h.healthy() and h.report()["healthy"]
    t["now"] += 299
    assert h.healthy()
    t["now"] += 2
    assert not h.healthy() and h.report()["seconds_since_success"] == 301.0
    h.failed("boom")
    assert h.report()["last_error"] == "boom"


# ---------------------------------------------------------------------------- private notes
import logging  # noqa: E402

SECRET = "---\ntitle: ZZSecretTitle\nsummary: ZZSecretSummary\nvisibility: private\n---\nZZSecretBody [[Link]]"
PUBLIC = "---\ntitle: ZZPublicTitle\nsummary: ZZPublicSummary\n---\nZZPublicBody"


def all_log_text(caplog) -> str:
    parts = []
    for r in caplog.records:
        parts.append(r.getMessage())
        parts.append(str(r.__dict__.get("exc_text") or ""))
        if r.exc_info:
            import traceback

            parts.append("".join(traceback.format_exception(*r.exc_info)))
    return "\n".join(parts)


async def test_private_note_is_never_indexed_and_leaves_only_id_and_md5(env, caplog):
    from brain.cli import configure_logging

    configure_logging()
    caplog.set_level(logging.DEBUG, logger="brain")
    d, g = env.drive, env.graph
    area = d.add_folder("ZZArea", env.root)
    sec = d.add_file("ZZSecretFile.md", SECRET, area)
    d.add_file("Pub.md", PUBLIC, area)
    run = await env.idx.bootstrap()
    assert g.titles() == {"ZZPublicTitle"} and sec not in g.notes
    row = await env.state.get_file(sec)
    assert row and row.private and row.name == "" and row.path == "" and row.title_key == ""
    assert row.md5 and run.changes >= 1
    assert all(isinstance(x, int) for e in env.events.items for x in e)
    assert all("Secret" not in w for w in run.warnings)
    # unchanged: skipped without another download
    before = d.calls["download"]
    await env.idx.poll_once()
    d.touch(sec)
    await env.idx.poll_once()
    assert d.calls["download"] == before and sec not in g.notes
    # edited but still private: re-checked, still absent
    d.edit(sec, SECRET + " more")
    await env.idx.poll_once()
    assert sec not in g.notes and d.calls["download"] == before + 1
    # nothing about it in any log line
    text = all_log_text(caplog)
    for needle in ("ZZSecret", "ZZArea/ZZSecretFile", "Link"):
        assert needle not in text, needle


async def test_note_that_becomes_private_is_deleted_and_back_again(env):
    d, g = env.drive, env.graph
    n = d.add_file("N.md", "---\ntitle: Visible\n---\nhello", env.root)
    await env.idx.bootstrap()
    assert g.titles() == {"Visible"}
    d.edit(n, "---\ntitle: Visible\nvisibility: private\n---\nhello")
    run = await env.idx.poll_once()
    assert g.titles() == set() and ("delete", n) in g.log and run and run.changes == 1
    assert env.events.items[-1] == (0, 0, 1)  # counted as a deletion; the event names nothing
    d.edit(n, "---\ntitle: Visible Again\n---\nhello")
    await env.idx.poll_once()
    assert g.titles() == {"Visible Again"}
    row = await env.state.get_file(n)
    assert row and not row.private and row.name == "N.md"


async def test_private_flag_in_broken_yaml_and_oversize_notes_fails_closed(env):
    d, g = env.drive, env.graph
    broken = d.add_file("B.md", "---\ntype: [oops\nvisibility: private\n---\nx", env.root)
    huge_private = d.add_file("H.md", "---\nvisibility: private\n---\n" + "x" * 1_100_000, env.root)
    huge_public = d.add_file("P.md", "---\ntype: note\n---\n" + "x" * 1_100_000, env.root)
    await env.idx.bootstrap()
    assert broken not in g.notes and huge_private not in g.notes
    assert huge_public in g.notes and g.notes[huge_public][1].metadata_only
    assert (
        d.download_ranges.count(16 * 1024) == 2
    )  # oversize files: head only, never the whole file


async def test_private_folder_is_never_indexed_nor_cached(env, caplog):
    from brain.cli import configure_logging

    configure_logging()
    caplog.set_level(logging.DEBUG, logger="brain")
    d, g = env.drive, env.graph
    priv = d.add_folder("_Private", env.root)
    sub = d.add_folder("ZZDeep", priv)
    d.add_file("A.md", PUBLIC, priv)
    d.add_file("B.md", PUBLIC.replace("ZZPublic", "ZZOther"), sub)
    d.add_file("Fine.md", "fine", env.root)
    d.add_file("C.md", "c", d.add_folder("_private", env.root))  # any case
    await env.idx.bootstrap()
    assert g.titles() == {"Fine"} and priv not in g.folders and sub not in g.folders
    assert set(env.idx.folders) == {env.root} and len(g.folders) == 1
    # changes inside it later are ignored too
    d.add_file("New.md", "new", priv)
    d.edit(
        next(iter(f.drive_id for f in await d.list_children(priv) if f.name == "A.md")), "edited"
    )
    await env.idx.poll_once()
    assert g.titles() == {"Fine"}
    text = all_log_text(caplog)
    assert "ZZPublic" not in text and "ZZDeep" not in text and "_Private" not in text


async def test_private_folder_only_counts_at_the_top_level(env):
    d, g = env.drive, env.graph
    nested = d.add_folder("_Private", d.add_folder("Business", env.root))
    d.add_file("X.md", "x", nested)
    await env.idx.bootstrap()
    assert g.titles() == {"X"}


async def test_rename_to_private_removes_the_subtree_and_back_restores_it(env):
    d, g = env.drive, env.graph
    area = d.add_folder("Area", env.root)
    inner = d.add_folder("Inner", area)
    d.add_file("N.md", "n", inner)
    d.add_file("M.md", "m", area)
    await env.idx.bootstrap()
    assert g.titles() == {"N", "M"}
    d.rename(area, "_Private")
    await env.idx.poll_once()
    assert g.titles() == set() and area not in g.folders and inner not in g.folders
    assert set(env.idx.folders) == {env.root}
    d.rename(area, "Area")
    await env.idx.poll_once()
    assert g.titles() == {"N", "M"} and inner in g.folders


async def test_move_note_in_and_out_of_the_private_folder(env):
    d, g = env.drive, env.graph
    priv = d.add_folder("_Private", env.root)
    n = d.add_file("N.md", "n", env.root)
    await env.idx.bootstrap()
    assert g.titles() == {"N"}
    d.move(n, priv)
    await env.idx.poll_once()
    assert g.titles() == set() and ("delete", n) in g.log
    d.move(n, env.root)
    await env.idx.poll_once()
    assert g.titles() == {"N"}


async def test_logs_and_health_never_contain_titles_summaries_or_paths(env, caplog):
    from brain.cli import configure_logging

    configure_logging()  # libraries (aiosqlite, neo4j, ...) are held at WARNING
    caplog.set_level(logging.DEBUG, logger="brain")
    d, g = env.drive, env.graph
    area = d.add_folder("ZZLogArea", env.root)
    d.add_file("ZZBroken.md", "---\ntype: [ZZYamlSecret\n---\nZZBody", area)  # parse_error path
    d.add_file("ZZSame.md", "one", area)
    d.add_file("zzsame.md", "two", env.root)  # duplicate titles
    huge = d.add_file("ZZHuge.md", "x" * 1_100_000, area)
    d.fail_next("download", 403, "insufficientPermissions")  # download error path
    d.add_file("ZZLocked.md", "locked", area)
    d.fail_next("list_children", 429, times=2)  # backoff path
    run = await env.idx.bootstrap()
    d.edit(huge, "y" * 1_100_000)
    g.fail_upserts = 1  # a failed batch: error text must be sanitised too
    d.add_file("ZZNew.md", "new", area)
    with pytest.raises(RuntimeError):
        await env.idx.poll_once()
    await env.idx.poll_once()
    env.idx.health.failed(
        __import__("brain.indexer", fromlist=["safe_error"]).safe_error(
            RuntimeError("ZZTitleInError")
        )
    )
    text = all_log_text(caplog) + str(env.idx.health.report()) + str(run.warnings)
    for needle in ("ZZ", "zzsame", "ZZLogArea"):
        assert needle not in text, (needle, [ln for ln in text.splitlines() if needle in ln][:2])
    assert "drive_id=" in text  # but the ids are there


def test_production_logging_keeps_libraries_quiet():
    from brain.cli import QUIET_LIBS, configure_logging

    root = logging.getLogger().level
    logging.getLogger().setLevel(logging.DEBUG)  # an operator turned the root up: libs stay quiet
    configure_logging()
    for name in QUIET_LIBS:
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING, name
    logging.getLogger().setLevel(root)


# ---------------------------------------------------------------------------- lost state = rebuild
async def test_state_loss_rebuilds_so_notes_deleted_meanwhile_disappear(env):
    d, g = env.drive, env.graph
    keep = d.add_file("Keep.md", "keep", env.root)
    gone = d.add_file("Gone.md", "gone", env.root)
    moved = d.add_file("Moved.md", "moved", env.root)
    await env.idx.bootstrap()
    assert g.titles() == {"Keep", "Gone", "Moved"}
    # the indexer is down; meanwhile Drive changes
    d.remove(gone)
    d.move(moved, d.add_folder("Elsewhere"))
    d.edit(keep, "keep v2")
    # ... and indexer.db is lost (new, empty state; the graph in Neo4j survived)
    fresh = await IndexerState.open(":memory:")
    idx2 = Indexer(d, g, fresh, env.root, sleep=env.sleep)
    await idx2.load()
    run = await idx2.poll_once()
    assert run and run.kind == "bootstrap"
    assert ("clear_all", "") in g.log
    assert g.titles() == {"Keep"} and gone not in g.notes and moved not in g.notes
    await fresh.close()


async def test_changed_root_rebuilds_and_drops_the_old_roots_notes(env):
    d, g = env.drive, env.graph
    other = d.add_folder("Other brain")
    d.add_file("Old.md", "old", env.root)
    d.add_file("New.md", "new", other)
    await env.idx.bootstrap()
    assert g.titles() == {"Old"}
    moved = Indexer(d, g, env.state, other, sleep=env.sleep)  # BRAIN_ROOT_FOLDER_ID changed
    await moved.load()  # resets the state (different root)
    await moved.poll_once()
    assert g.titles() == {"New"}


# ---------------------------------------------------------------------------- hardening
async def test_indexer_db_is_owner_only(tmp_path):
    import stat

    path = tmp_path / "data" / "indexer.db"
    st = await IndexerState.open(str(path))
    await st.set("k", "v")
    await st.close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


async def test_what_the_agents_write_themselves_is_not_counted(env):
    """Item 15: Jarvis's and the librarian's own notes would call a review pass with nothing to review."""
    d = env.drive
    await env.idx.bootstrap()
    agents = d.add_folder("_Agents", env.root)
    jarvis = d.add_folder("Jarvis", agents)
    env.events.items.clear()
    note_id = d.add_file("Day.md", "v1", jarvis)
    d.add_file("Mine.md", "a person wrote this", env.root)
    await env.idx.poll_once()
    assert env.events.items == [(1, 0, 0)] and "Day" in env.graph.titles()  # indexed all the same
    d.edit(note_id, "v2")
    d.trash(note_id)
    await env.idx.poll_once()
    assert env.events.items == [(1, 0, 0)]


@pytest.mark.parametrize(
    ("error", "source"),
    [
        (AuthExpired("x"), "google"),
        (DriveError(503, "backendError"), "google"),
        (DriveError(400, "badRequest"), "ours"),
        (ConnectionRefusedError(), "network"),
        (TimeoutError(), "network"),
        (type("ServerNotFoundError", (Exception,), {})(), "network"),
        (OSError(errno.ENETUNREACH, "x"), "network"),
        (FileNotFoundError(), "ours"),
        (KeyError("x"), "ours"),
        (ServiceUnavailable("x"), "neo4j"),
        (CypherSyntaxError(), "ours"),
    ],
)
def test_whose_fault_a_failed_poll_is(error, source):
    assert error_source(error) == source
    h = Health()
    h.failed(safe_error(error), error_source(error))
    assert h.report()["error_source"] == source and h.report()["seconds_since_try"] is not None


async def test_the_librarians_own_edit_calls_no_pass(env):
    d = env.drive
    theirs = d.add_file("Theirs.md", "one", env.root)
    ours = d.add_file("Ours.md", "one", env.root)
    await env.idx.bootstrap()
    env.events.items.clear()
    d._nodes[ours].file.mine = True  # noqa: SLF001  last edited with the indexer's own sign-in
    d.edit(theirs, "two")
    d.edit(ours, "two")
    await env.idx.poll_once()
    assert env.events.items == [(0, 1, 0)]
