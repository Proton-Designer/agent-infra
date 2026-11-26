"""W2-8: the Brain write paths, end to end, for scripts/staging-smoke.sh --brain-writes.

Real code, throwaway everything: the indexer, brain-mcp, the brain_write server, the nightly job and the owner console are wired
as in production, against a FAKE Drive in this process (no Google client is ever built) and a scratch Neo4j container that is
removed afterwards. Identities come from the throwaway staging hub. The report holds check names and short facts only."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # brain is imported inside the checks

IMAGE = "neo4j:2026.10"  # as tests/brain/test_graph_live.py
MARK = "BODYMARK7f3a"  # in every note BODY: it must never reach the graph
NAMES = (
    "bw: indexed into a scratch Neo4j, private note left out",
    "bw: rebuild diff empty, no note body in the graph",
    "bw: detectors report the dead link",
    "bw: a broken note gives a finding, not corruption",
    "bw: nightly clean, then tells Ayman when the graph drifts",
    "bw: two proposals on one base: one applied, one stale",
    "bw: note moved or renamed after propose: nothing written",
    "bw: a lease keeps a second applier out",
    "bw: private/restricted/no-content get no proposal",
    "bw: audience change waits for Ayman's console yes",
    "bw: only Ayman's console login can accept",
    "bw: write guards refuse each class, note unchanged",
    "bw: refusals counted; control without guards writes",
    "bw: playbook bullets are added, never rewritten",
    "bw: a link suggestion never names a closed note",
    "bw: BRAIN_PPR off: search_notes is exactly v2",
)


class Drive:
    """The WriteDrive slice of brain_write over the SAME fake Drive the indexer and brain-mcp read. As in the fake (and as we
    understand Drive), a rename or a move does not change modifiedTime."""

    def __init__(self, fake: Any) -> None:
        self.fake = fake

    def get(self, file_id: str) -> dict[str, Any]:
        node = self.fake._nodes[file_id]  # noqa: SLF001
        f = node.file
        return {
            "id": f.drive_id, "name": f.name, "mimeType": f.mime_type, "parents": list(f.parents), "trashed": f.trashed,
            "modifiedTime": f.modified_time,
            "capabilities": {"canEdit": True, "canRename": True, "canMoveItemWithinDrive": True},
        }  # fmt: skip

    def read_full(self, file_id: str, mime: str) -> str:
        return self.fake._nodes[file_id].content.decode()  # noqa: SLF001

    def read_text(self, file_id: str, mime: str, cap: int) -> str:
        return self.read_full(file_id, mime)[: cap * 4]

    def text(self, file_id: str) -> str:
        return self.read_full(file_id, "")

    def update_content(self, file_id: str, markdown: str, mime: str) -> dict[str, Any]:
        self.fake.edit(file_id, markdown)
        return self.get(file_id)

    def rename(self, file_id: str, name: str) -> dict[str, Any]:
        self.fake.rename(file_id, name)
        return self.get(file_id)

    def move(self, file_id: str, add_parent: str, remove_parent: str) -> dict[str, Any]:
        self.fake.move(file_id, add_parent)
        return self.get(file_id)


def fake_drive() -> Any:
    from brain.drive import FakeDrive

    class Long(FakeDrive):  # brain_write takes Drive ids of 10 characters or more
        def _new_id(self) -> str:
            return f"stagingid{len(self._nodes):06d}"

    return Long()


def note(title: str, body: str, kind: str = "project", extra: str = "") -> str:
    return (
        f"---\ntype: {kind}\nsummary: {title} summary\n{extra}---\n# {title}\n\n{body}\n\n{MARK}\n"
    )


def vault(fake: Any) -> dict[str, str]:
    ids = {"root": fake.add_folder("Atlas")}
    ids["business"] = fake.add_folder("Business", ids["root"])
    ids["archive"] = fake.add_folder("Archive", ids["business"])
    ids["personal"] = fake.add_folder("Personal", ids["root"])
    ids["deenf"] = fake.add_folder("Deen", ids["personal"])
    ids["privatef"] = fake.add_folder("_Private", ids["root"])
    words = " ".join(f"word{i}" for i in range(140))
    for key, name, folder, text in (
        ("alpha", "Alpha.md", "business", note("Alpha", "line one\nline two\n\n[[Beta]] and [[Nowhere Note]]")),
        ("beta", "Beta.md", "business", note("Beta", "beta body, see [[Alpha]]")),
        ("gamma", "Gamma.md", "business", note("Gamma", "gamma body, see [[Alpha]]")),
        ("mover", "Mover.md", "business", note("Mover", "line one\nline two")),
        ("renamed", "Renamed.md", "business", note("Renamed", "line one\nline two")),
        ("leased", "Leased.md", "business", note("Leased", "line one\nline two")),
        ("aud", "Audience.md", "business", note("Audience", "line one\nline two")),
        ("guard", "Guard.md", "business", note("Guard", words)),
        ("loose", "Loose.md", "business", note("Loose", words)),
        ("play", "Playbook.md", "business", note("Playbook", "## Rules\n\n- keep the first rule", "playbook")),
        ("linka", "Link Source.md", "business", note("Link Source", "source body")),
        ("linkb", "Link Target.md", "business", note("Link Target", "target body")),
        ("linkc", "Closing Target.md", "business", note("Closing Target", "closing body")),
        ("linkd", "Other Source.md", "business", note("Other Source", "other body")),
        ("deen", "Quiet Hours.md", "deenf", note("Quiet Hours", "restricted body")),
        ("hidden", "Hidden.md", "privatef", note("Hidden", "private body")),
    ):  # fmt: skip
        ids[key] = fake.add_file(name, text, ids[folder])
    return ids


def secret_file(path: Path, value: str) -> str:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(value)
    return str(path)


def start_neo4j(password: str) -> Any:
    from testcontainers.neo4j import Neo4jContainer

    box = Neo4jContainer(IMAGE, password=password)
    box.with_env("NEO4J_server_memory_heap_initial__size", "256m")
    box.with_env("NEO4J_server_memory_heap_max__size", "512m")
    box.with_env("NEO4J_server_memory_pagecache_size", "128m")
    box.start()
    return box


class Writes:
    """The brain_write MCP server, called in process (its stdio transport adds nothing to check)."""

    def __init__(self, server: Any) -> None:
        self.server = server

    async def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        result = await self.server.call_tool(name, args)
        content = getattr(result, "content", result)
        if isinstance(content, tuple):
            content = content[0]
        return json.loads(content[0].text)


def edit(old: str, new: str) -> list[dict[str, Any]]:
    return [{"op": "edit_note", "old_text": old, "new_text": new}]


async def run(c: Any, url: str, record: Callable[[str, bool | None, object], None]) -> None:
    """`url`: where to serve brain-mcp (the staging hub's console is pointed at it)."""
    done: set[str] = set()

    def check(i: int, ok: bool, fact: object = "") -> None:
        done.add(NAMES[i])
        record(NAMES[i], ok, fact)

    work = Path(c.a.scratch, "writes")
    work.mkdir(mode=0o700, exist_ok=True)  # noqa: ASYNC240
    password = secrets.token_urlsafe(18)
    try:
        box = await asyncio.to_thread(start_neo4j, password)
    except Exception as e:  # noqa: BLE001  no Docker is a failure of this run, said plainly
        record("bw: scratch Neo4j started", False, f"{type(e).__name__} (is Docker running?)")
        return
    try:
        await scenarios(c, url, work, box.get_connection_url(), password, check)
    finally:
        await asyncio.to_thread(box.stop)
        for name in NAMES:
            if name not in done:
                record(name, False, "not reached")


async def scenarios(c: Any, url: str, work: Path, uri: str, password: str, check: Any) -> None:  # noqa: C901
    import uvicorn

    import brain.service as service
    from brain import findings, link_suggest, nightly, proposals, rebuild_diff, search, write_mcp
    from brain.config import BrainSettings
    from brain.mcp import __main__ as mcp_main
    from brain.mcp.access import from_introspection
    from brain.mcp.config import BrainMcpSettings
    from brain.mcp.reader import Neo4jReader

    fake = fake_drive()
    ids = vault(fake)
    drive = Drive(fake)
    port = int(url.rsplit(":", 1)[1])
    # the indexer's own hub identity (notices are accepted from it only)
    sender = "staging-indexer"
    try:
        c.make(sender, "hub:read,hub:send", kind="sdk_worker")
    except RuntimeError:
        c.tok[sender] = c.token_from(c.cli("token", "rotate", sender))
    os.environ.update(
        BRAIN_ROOT_FOLDER_ID=ids["root"], BRAIN_NEO4J_URI=uri, BRAIN_NEO4J_USER="neo4j",
        BRAIN_NEO4J_PASSWORD_FILE=secret_file(work / "neo4j_password", password),
        BRAIN_STATE_PATH=str(work / "indexer.db"), BRAIN_USAGE_DB=str(work / "usage.db"), BRAIN_USAGE_LOG="1",
        BRAIN_HUB_URL=c.a.hub, BRAIN_HUB_TOKEN_FILE=secret_file(work / "indexer_token", c.tok[sender]),
        BRAIN_SERVICE_TOKEN_FILE=str(Path(c.a.scratch, "brain_service_token")), BRAIN_WRITE_LOG=str(work / "write.log"),
        BRAIN_GOOGLE_SA_KEY_FILE=str(work / "none"), BRAIN_TOKEN_FILE=str(work / "none"), BRAIN_HOST="127.0.0.1",
        BRAIN_INDEXER_V2="1", BRAIN_DETECTORS="1", BRAIN_NIGHTLY="1", BRAIN_PROPOSALS="1", BRAIN_WRITE_GUARDS="1",
        BRAIN_ADMIN_VIEWS="1", BRAIN_ACE="1", BRAIN_LINK_SUGGEST="1", BRAIN_BUDGETS="1", BRAIN_SEARCH="hybrid",
        BRAIN_INDEX_NOTE="1",
    )  # fmt: skip
    # the one substitution: where the real wiring would build a Google client, it gets the fake Drive
    service.resolve_credentials = lambda *a, **kw: SimpleNamespace(creds=None, kind="fake")  # type: ignore[assignment]
    service.GoogleDrive = SimpleNamespace(from_credentials=lambda creds: fake)  # type: ignore[assignment,misc]
    mcp_main.note_source = lambda s: fake  # type: ignore[assignment]

    settings = BrainSettings()
    indexer, graph, state, events, _ = await service.build(settings)
    server = serving = None
    try:

        async def poll() -> None:
            await indexer.poll_once()

        async def live() -> tuple[dict[str, Any], set[tuple[str, str, str]]]:
            return await graph.snapshot()

        async def difference() -> list[str]:
            built = await rebuild_diff.build_in_memory(fake, ids["root"], settings.indexer_v2)
            return rebuild_diff.diff(await graph.snapshot(), built)

        async def cypher(query: str, **params: Any) -> list[dict[str, Any]]:
            async with graph._driver.session() as s:  # noqa: SLF001
                return await (await s.run(query, **params)).data()

        def found(drive_id: str) -> list[str]:
            rows = findings.read(settings.state_path) or []
            return sorted({f["kind"] for f in rows if drive_id in f["notes"]})

        # ---- indexer v2, detectors, rebuild diff, nightly -----------------------------------------------------------------------
        await indexer.bootstrap(rebuild=True)
        notes, edges = await live()
        absent = {"root", "business", "archive", "personal", "deenf", "privatef", "hidden"}
        files = {v for k, v in ids.items() if k not in absent}
        check(
            0,
            set(notes) == files,
            f"{len(notes)} of {len(files)} notes; private present: {ids['hidden'] in notes}",
        )
        leaked = await cypher(
            "MATCH (n) UNWIND keys(n) AS k WITH n, k WHERE toString(n[k]) CONTAINS $m RETURN count(*) AS c",
            m=MARK,
        )
        diff0 = await difference()
        check(
            1,
            diff0 == [] and leaked[0]["c"] == 0,
            f"{len(diff0)} differences; properties holding body text: {leaked[0]['c']}",
        )
        check(2, "dead_link" in found(ids["alpha"]), f"alpha: {found(ids['alpha'])}")

        good = drive.text(ids["gamma"])
        fake.edit(ids["gamma"], f"---\nsummary: [broken\n---\nchanged {MARK}\n")
        await poll()
        after, _ = await live()

        def facts(n: dict[str, Any]) -> dict[str, Any]:
            return {p: v for p, v in n.items() if p not in rebuild_diff.IGNORED | {"modified_time"}}

        others_same = all(
            facts(after.get(k, {})) == facts(v) for k, v in notes.items() if k != ids["gamma"]
        ) and set(after) <= set(notes)
        # W2-12: a header that does not parse leaves a bare pointer (file name, folder domain), nothing read from the text
        bare = after.get(ids["gamma"], {})
        stripped = bool(bare) and not bare.get("summary") and MARK not in str(bare)
        said, broken_diff = found(ids["gamma"]), await difference()
        # and one that may be trying to say "private" is left out altogether
        fake.edit(ids["gamma"], f"---\nvisibility: [private\n---\nchanged {MARK}\n")
        await poll()
        closed = ids["gamma"] not in (await live())[0]
        fake.edit(ids["gamma"], good)
        await poll()
        back, _ = await live()
        check(
            3,
            others_same and stripped and closed and bool(said) and broken_diff == []
            and facts(back.get(ids["gamma"], {})) == facts(notes[ids["gamma"]]) and not found(ids["gamma"]),
            f"others unchanged: {others_same}; bare pointer: {stripped}; maybe-private left out: {closed}; finding: {said}; "
            f"diff {len(broken_diff)}; restored after fix: {ids['gamma'] in back}",
        )  # fmt: skip

        async def night() -> dict[str, Any]:
            return await nightly.run_live(BrainSettings(), str(work / "usage.db"))

        def told() -> list[tuple[str, str]]:
            """(alert key, text) of every rebuild notice in Ayman's own DM, from the THROWAWAY database."""
            hub = sqlite3.connect(Path(c.a.scratch, "hub.db"), timeout=10)
            try:
                return hub.execute(
                    "SELECT json_extract(data,'$.alert'), body FROM messages WHERE room_id='dm:ayman:system'"
                    " AND json_extract(data,'$.alert') LIKE 'brain:rebuild_diff:%'"
                ).fetchall()
            finally:
                hub.close()

        before = told()
        clean, quiet = await night(), told()
        await cypher("MATCH (n:Note {drive_id: $id}) SET n.summary = 'drifted'", id=ids["beta"])
        drifted, notices = await night(), told()
        await indexer.bootstrap(rebuild=True)
        healed = await difference()
        check(
            4,
            clean["rebuild_differences"] == 0 and clean["errors"] == [] and drifted["rebuild_differences"] >= 1
            and len(notices) == len(quiet) + 1 and ids["beta"] in str(notices) and healed == [],
            f"clean {clean['rebuild_differences']} diffs {clean['errors']}; drifted {drifted['rebuild_differences']}; "
            f"notices {len(before)}->{len(quiet)}->{len(notices)}; after rebuild {len(healed)}",
        )  # fmt: skip

        # ---- proposals: brain-mcp proposes, brain_write applies, the console accepts --------------------------------------------
        server = uvicorn.Server(
            uvicorn.Config(
                cast(Any, mcp_main.build()), host="127.0.0.1", port=port, log_level="warning"
            )
        )
        serving = asyncio.create_task(server.serve())
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.1)
        db = proposals.proposals_path(settings.state_path)
        writes = Writes(
            write_mcp.build_server(
                write_mcp.Writer(drive, root_id=ids["root"], log_path=str(work / "write.log")),
                proposals_db=write_mcp._proposals_db(),  # noqa: SLF001
            )
        )
        p1, p2, looker = c.a.tag + "-p1", c.a.tag + "-p2", c.a.tag + "-p3"
        for who, scopes in ((p1, "hub:read,brain:read,brain:read_content"), (p2, "hub:read,brain:read,brain:read_content"),
                            (looker, "hub:read,brain:read")):  # fmt: skip
            c.make(who, scopes)

        async def propose(
            who: str, key: str, ops: list[dict[str, Any]], base: str | None = None
        ) -> Any:
            base = base or drive.get(ids[key])["modifiedTime"]
            return await c.tool(
                who,
                "propose_edit",
                {"drive_id": ids[key], "base_modified": base, "ops": ops},
                base=url,
            )

        async def apply(made: Any) -> dict[str, Any]:
            return await writes.call("apply_proposal", {"proposal_id": made["id"]})

        read1 = await c.tool(p1, "read_note", {"drive_id": ids["alpha"]}, base=url)
        base = str((read1 or {}).get("modified_time") or drive.get(ids["alpha"])["modifiedTime"])
        one = await propose(p1, "alpha", edit("line one", "line one by p1"), base)
        two = await propose(p2, "alpha", edit("line two", "line two by p2"), base)
        first, second = await apply(one), await apply(two)
        text = drive.text(ids["alpha"])
        await poll()
        blank = sqlite3.connect(db)
        kept = " ".join(
            str(r) for r in blank.execute("SELECT ops FROM proposals WHERE state!='pending'")
        )
        blank.close()
        check(
            5,
            first.get("state") == "applied" and second.get("state") == "stale" and "by p1" in text and "by p2" not in text
            and "line one" not in kept and await difference() == [],
            f"{first.get('state')}/{second.get('state')}; second change written: {'by p2' in text}; decided rows keep text: "
            f"{'line one' in kept}",
        )  # fmt: skip

        moved = await propose(p1, "mover", edit("line one", "line one moved"))
        renamed = await propose(p1, "renamed", edit("line one", "line one renamed"))
        fake.move(ids["mover"], ids["privatef"])  # the indexer has not polled yet
        fake.rename(ids["renamed"], "Renamed Again.md")
        r_moved, r_renamed = await apply(moved), await apply(renamed)
        written = [k for k in ("mover", "renamed") if "line one " in drive.text(ids[k])]
        check(
            6,
            r_moved.get("state") in ("stale", "rejected")
            and r_renamed.get("state") == "stale"
            and not written,
            f"moved into _Private: {r_moved.get('state')}; renamed: {r_renamed.get('state')}; written: {written or 'nothing'}",
        )
        await poll()

        held = await propose(p1, "leased", edit("line one", "line one leased"))
        proposals.lease(db, ids["leased"], "someone-else")
        blocked = await apply(held)
        untouched = "leased" not in drive.text(ids["leased"])
        proposals.release(db, ids["leased"], "someone-else")
        freed = await apply(held)
        check(
            7,
            blocked.get("error") == "409" and untouched and freed.get("state") == "applied",
            f"while held: {blocked.get('error') or blocked.get('state')}; after release: {freed.get('state')}",
        )

        before = len(proposals.rows(db, None))
        refusals = [
            await propose(p1, "deen", edit("restricted body", "x")),
            await propose(p1, "hidden", edit("private body", "x")),
            await propose(looker, "beta", edit("beta body", "x")),
        ]
        got = [str(r)[:40] for r in refusals]
        listed = await c.tool(p1, "__list__", {}, base=url)
        check(
            8,
            all(isinstance(r, str) for r in refusals) and "404" in str(refusals[0]) and "404" in str(refusals[1])
            and len(proposals.rows(db, None)) == before and not [t for t in listed if t.startswith(("apply", "reject"))],
            f"{got}; apply/reject tool on brain-mcp: {[t for t in listed if t.startswith(('apply', 'reject'))]}",
        )  # fmt: skip

        hide = await propose(
            p1, "aud", [{"op": "set_frontmatter", "fields": {"visibility": "private"}}]
        )
        wait1, wait2 = await apply(hide), await apply(hide)
        direct = await writes.call(
            "set_frontmatter",
            {"file_id": ids["aud"], "fields": {"visibility": "private"},
             "expected_modified_time": drive.get(ids["aud"])["modifiedTime"]},
        )  # fmt: skip
        not_written = "private" not in drive.text(ids["aud"])

        async def decide(token: str) -> Any:
            return await c.http.post(
                f"/dashboard/brain/proposals/{hide['id']}/accept",
                headers={"Cookie": f"hub_session={token}", "HX-Request": "true"},
            )

        agent_try = await decide(c.tok[p1])
        no_csrf = await c.http.post(
            f"/dashboard/brain/proposals/{hide['id']}/accept",
            headers={"Cookie": f"hub_session={c.tok['ayman']}"},
        )
        still = proposals.get(db, hide["id"]) or {}
        check(
            10,
            agent_try.status_code in (302, 303, 401, 403, 404) and no_csrf.status_code == 403 and not still.get("accepted_by_owner"),
            f"agent token {agent_try.status_code}; owner cookie without HX header {no_csrf.status_code}",
        )  # fmt: skip
        page = await c.http.get(
            "/dashboard/brain/proposals", headers={"Cookie": f"hub_session={c.tok['ayman']}"}
        )
        yes = await decide(c.tok["ayman"])
        applied = await apply(hide)
        await poll()
        gone, _ = await live()
        check(
            9,
            wait1.get("state") == "pending" == wait2.get("state") and "waits for Ayman" in str(wait2.get("reason"))
            and direct.get("error") == "refused" and not_written and "Audience" in page.text and yes.status_code == 200
            and applied.get("state") == "applied" and ids["aud"] not in gone and proposals.get(db, hide["id"]) is None,
            f"before yes: {wait1.get('state')}/{wait2.get('state')}, direct write {direct.get('error')}; console {yes.status_code}; "
            f"then {applied.get('state')}; in graph: {ids['aud'] in gone}; its proposals kept: {proposals.get(db, hide['id']) is not None}",
        )  # fmt: skip

        before = drive.text(ids["play"])
        bullets = [
            {
                "op": "add_bullets",
                "section": "Rules",
                "bullets": ["second rule", "keep the first rule"],
            }
        ]
        added = await apply(await propose(p1, "play", bullets))
        after = drive.text(ids["play"])
        refused = await propose(
            p1, "beta", [{"op": "add_bullets", "section": "", "bullets": ["x"]}]
        )
        left = iter(after.splitlines())
        check(
            13,
            added.get("state") == "applied" and "- second rule" in after and after.count("keep the first rule") == 1
            and all(any(x == y for y in left) for x in before.splitlines()) and isinstance(refused, str) and "422" in refused,
            f"{added.get('state')}; on a note that is not a playbook: {str(refused)[-60:]}",
        )  # fmt: skip

        async def suggest(source: str, target: str) -> dict[str, Any]:
            await link_suggest.propose(
                fake, [link_suggest.Suggestion(ids[source], ids[target], 3.0, ())], db
            )
            return next(p for p in proposals.rows(db) if p["note_id"] == ids[source])

        good = await apply(await suggest("linka", "linkb"))
        closing = await suggest("linkd", "linkc")
        fake.move(
            ids["linkc"], ids["privatef"]
        )  # closed after it was suggested; the indexer has not polled yet
        bad = await apply(closing)
        named = "Closing Target" in drive.text(ids["linkd"])
        check(
            14,
            good.get("state") == "applied" and "[[Link Target]]" in drive.text(ids["linka"]) and bad.get("state") == "rejected"
            and not named and "Closing Target" not in str(bad),
            f"{good.get('state')}; target closed since: {bad.get('state')}, its title written: {named}",
        )  # fmt: skip

        # W2-17: PageRank is kept off. What brain-mcp serves must be the v2 ranking, note for note
        reader = Neo4jReader(graph._driver)  # noqa: SLF001
        access = from_introspection({"agent_id": p1, "tier": "local", "scopes": ["brain:read"]})
        assert access is not None
        differ, compared = [], 0
        for query in (
            "alpha",
            "beta",
            "source",
            "target",
            "playbook rule",
            "line one",
            "gamma note",
        ):
            served = await c.tool(p1, "search_notes", {"query": query, "k": 10}, base=url)
            got = (
                [h["drive_id"] for h in served.get("results", [])]
                if isinstance(served, dict)
                else ["error"]
            )
            v2 = [h["drive_id"] for h in search.rank(await reader.corpus(access), query, 50)]
            compared += len(got)
            if got != v2[: len(got)] or (v2 and not got):
                differ.append(query)
        check(
            15,
            not BrainMcpSettings().ppr and compared > 0 and not differ,
            f"{compared} hits compared; differ: {differ or 'none'}",
        )

        await guards(drive, writes, ids, work, check)
    finally:
        if server is not None and serving is not None:
            server.should_exit = True
            await asyncio.wait_for(serving, 20)
        await state.close()
        await graph.close()
        close = getattr(events, "close", None)
        if close:
            await close()


async def guards(drive: Drive, writes: Writes, ids: dict[str, str], work: Path, check: Any) -> None:
    """One write per refusal class through the brain_write tools; the note must be byte for byte as before."""
    from brain import write_mcp

    target = ids["guard"]
    text, name = drive.text(target), drive.get(target)["name"]
    key = (
        "AKIA" + "Q" * 16
    )  # shaped like an access key, built here so no key-like literal sits in the repo
    now = lambda: drive.get(target)["modifiedTime"]  # noqa: E731

    def swap(old: str, new: str) -> tuple[str, dict[str, Any]]:
        return "edit_note", {
            "file_id": target,
            "old_text": old,
            "new_text": new,
            "expected_modified_time": now(),
        }

    def whole(new: str) -> tuple[str, dict[str, Any]]:
        return "update_note", {"file_id": target, "markdown": new, "expected_modified_time": now()}

    cases: list[tuple[str, str, tuple[str, dict[str, Any]]]] = [
        ("secret", "secrets never", swap("word5 ", f"word5 {key} ")),
        ("hidden char", "zero-width", swap("word5 ", "wo​rd5 ")),
        ("bidi", "bidi", swap("word5 ", "word5 ‮abc ")),
        ("cut marker", "truncation", swap("word5 ", "word5 [truncated, call with offset=100] ")),
        ("stops early", "stops early", whole(text[: len(text) // 2])),
        ("header lost", "lose the note's frontmatter", whole(text.split("---\n", 2)[2])),
        ("header unparseable", "would not parse", swap("type: project", "type: [project")),
        ("header wrong type", "instead of text", swap("type: project", "type:\n  - project")),
        ("rewrite", "replace more than", whole(text.split("# Guard")[0] + "# Guard\n\n" + "other " * 200 + "\n")),
        ("name loses .md", ".md", ("rename_note", {"file_id": target, "new_title": "Guard"})),
        ("hidden char in name", "zero-width", ("rename_note", {"file_id": target, "new_title": "Gu​ard.md"})),
    ]  # fmt: skip
    wrong, echoed = [], False
    for label, says, (tool, args) in cases:
        out = await writes.call(tool, args)
        message = str(out.get("message", ""))
        echoed = echoed or key in message
        if (
            out.get("error") != "refused"
            or says not in message
            or drive.text(target) != text
            or drive.get(target)["name"] != name
        ):
            wrong.append(f"{label}: {out.get('error') or 'written'} {message[:40]}")
    fine = await writes.call(*swap("word7 ", "word7 added "))
    check(
        11,
        not wrong and not echoed and "word7 added" in drive.text(target) and "error" not in fine,
        "; ".join(wrong)
        or f"{len(cases)} writes refused, secret echoed: {echoed}, ordinary edit written",
    )
    counts: dict[str, int] = {}
    log = sqlite3.connect(work / "usage.db")
    for reason, n in log.execute("SELECT reason, COUNT(*) FROM refusals GROUP BY reason"):
        counts[reason] = n
    log.close()
    loose = write_mcp.Writer(
        drive, root_id=ids["root"], log_path=str(work / "write.log"), guards=False
    )
    await asyncio.to_thread(
        loose.edit_note,
        ids["loose"],
        "word5 ",
        f"word5 {key} ",
        drive.get(ids["loose"])["modifiedTime"],
    )
    wanted = {"secret", "invisible_chars", "truncated", "frontmatter", "rewrite", "name"}
    check(
        12,
        wanted <= set(counts) and key in drive.text(ids["loose"]),
        f"counted {counts}; same write with guards off landed: {key in drive.text(ids['loose'])}",
    )
