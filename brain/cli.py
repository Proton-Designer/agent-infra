"""`brain` CLI: auth, run, rebuild, status. Run with `uv run python -m brain ...`."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from typing import Any

import typer

from brain import company
from brain.auth import (
    AuthError,
    check_credentials,
    load_service_account,
    resolve_credentials,
    run_auth_flow,
)
from brain.config import get_settings
from brain.indexer import IndexerError
from brain.service import build, load_graph, serve, token_store
from brain.state import IndexerState

QUIET_LIBS = ("aiosqlite", "neo4j", "httpx", "httpcore", "googleapiclient", "google", "urllib3")


def configure_logging() -> None:
    """INFO for brain.*; libraries stay at WARNING even if the root is turned up, because their
    DEBUG output includes SQL parameters and Bolt messages (note titles). Our own log lines carry
    drive_id only."""
    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    for name in QUIET_LIBS:
        logging.getLogger(name).setLevel(logging.WARNING)


app = typer.Typer(help="Brain indexer: Google Drive -> Neo4j pointer graph", no_args_is_help=True)


def _fail(msg: str) -> typer.Exit:
    typer.echo(f"error: {msg}", err=True)
    return typer.Exit(1)


@app.command()
def auth(
    client_json: str = typer.Option(
        "", help="OAuth Desktop client JSON (default: BRAIN_OAUTH_CLIENT_JSON)"
    ),
    no_browser: bool = typer.Option(False, help="Print the URL instead of opening a browser"),
    check: bool = typer.Option(
        False, help="Only verify the saved credentials (refreshes the token)"
    ),
    forget: bool = typer.Option(False, help="Delete the saved credentials"),
) -> None:
    """Authorize read-only Drive access (interactive: needs a human at a browser)."""
    settings = get_settings()
    store = token_store(settings)
    try:
        if forget:
            store.delete()
            typer.echo("saved credentials deleted")
            return
        if check:
            resolved = resolve_credentials(settings.google_sa_key_file, store)
            check_credentials(resolved.creds)
            typer.echo(f"credentials OK: {resolved.describe()}")
            return
        if load_service_account(settings.google_sa_key_file) is not None:
            typer.echo(
                "a service account key is configured and takes precedence: no browser step is needed "
                "(run `brain auth --check`). Continuing with the OAuth flow anyway as asked."
            )
        run_auth_flow(client_json or settings.oauth_client_json, store, open_browser=not no_browser)
    except AuthError as e:
        raise _fail(str(e)) from e
    typer.echo("saved: refresh token stored (Keychain or 0600 file); scope drive.readonly only")


@app.command()
def run() -> None:
    """Run the indexer loop and GET /healthz until stopped."""
    configure_logging()
    try:
        asyncio.run(serve(get_settings()))
    except IndexerError as e:
        raise _fail(str(e)) from e


@app.command()
def rebuild(
    diff: bool = typer.Option(
        False, "--diff", help="build in memory and compare with the live graph; change nothing"
    ),
) -> None:
    """Drop the graph and indexer state, then re-crawl Drive (the graph is derived data)."""
    configure_logging()
    if diff:
        from brain.rebuild_diff import run_live

        try:
            lines = asyncio.run(run_live(get_settings()))
        except IndexerError as e:
            raise _fail(str(e)) from e
        typer.echo("\n".join(lines) if lines else "no differences")
        raise typer.Exit(1 if lines else 0)

    async def go() -> None:
        indexer, graph, state, _events, _drive = await build(get_settings())
        try:
            run_ = await indexer.bootstrap(rebuild=True)
            typer.echo(
                f"rebuilt: {run_.changes} changes, {run_.errors} errors, {len(run_.warnings)} warnings"
            )
            settings = get_settings()
            if settings.embeddings == "ollama":  # suggestions are derived data too: recreate them
                n = await graph.suggest_links(SUGGEST_THRESHOLD, SUGGEST_TOP_K)
                typer.echo(
                    f"suggested links recreated: {n} (review with `brain suggest-links --list`)"
                )
        finally:
            await state.close()
            await graph.close()

    try:
        asyncio.run(go())
    except (IndexerError, AuthError) as e:
        raise _fail(str(e)) from e


@app.command()
def lint(
    broken: bool = typer.Option(False, "--broken", help="notes whose frontmatter does not parse"),
    propose: bool = typer.Option(
        False, "--propose", help="also store a fix proposal per note (BRAIN_PROPOSALS=1)"
    ),
) -> None:
    """Read-only on Drive and safe beside the indexer: drive ids and error classes only, never a title."""
    if not broken:
        raise _fail("nothing to check: use --broken")
    configure_logging()
    from brain import lint as checks
    from brain import proposals
    from brain.service import open_drive

    settings = get_settings()
    if propose and not proposals.enabled():
        raise _fail("proposals are off: set BRAIN_PROPOSALS=1")

    async def go() -> tuple[list[Any], dict[str, str]]:
        drive = open_drive(settings)
        found, indexer = await checks.find(drive, settings.root_folder_id)
        done: dict[str, str] = {}
        if propose:
            db = proposals.proposals_path(settings.state_path)
            done = await checks.propose(drive, indexer, found, db)
        return found, done

    try:
        found, done = asyncio.run(go())
    except (IndexerError, AuthError) as e:
        raise _fail(str(e)) from e
    for b in found:
        state = "indexed as a bare pointer" if b.indexed else "not indexed"
        typer.echo(f"{b.drive_id}  {b.error}  {state}" + (f"  {done[b.drive_id]}" if done else ""))
    typer.echo(f"{len(found)} notes with broken frontmatter")


@app.command()
def nightly() -> None:
    """TASK-239: rebuild diff, all detectors, today's health row, trend notices. Does nothing unless BRAIN_NIGHTLY=1."""
    configure_logging()
    settings = get_settings()
    if not settings.nightly:
        typer.echo("nightly is off (BRAIN_NIGHTLY=1 turns it on)")
        return
    from brain.mcp.config import BrainMcpSettings
    from brain.nightly import run_live

    try:
        row = asyncio.run(run_live(settings, BrainMcpSettings().usage_db))
    except (IndexerError, AuthError) as e:
        raise _fail(str(e)) from e
    typer.echo(
        f"nightly {row['day']}: {row['notes']} notes, {row['rebuild_differences']} rebuild differences, "
        f"errors: {', '.join(row['errors']) or 'none'}"
        + (f", ran during sleep ({row['slept_s']} s)" if "slept_s" in row else "")
    )
    raise typer.Exit(1 if row["errors"] else 0)


@app.command("index")
def index_cmd(
    domain: str = typer.Option("", "--domain", help="only this domain, e.g. business/mhb"),
    max_tokens: int = typer.Option(
        0, "--max-tokens", help="budget (default BRAIN_INDEX_MAX_TOKENS)"
    ),
) -> None:
    """Print the Brain INDEX (TASK-220) as the owner sees it, every domain. Reads the graph only; nothing is written."""
    from neo4j import AsyncGraphDatabase

    from brain import index_note
    from brain.mcp.access import from_introspection
    from brain.mcp.config import BrainMcpSettings
    from brain.mcp.reader import Neo4jReader

    s = BrainMcpSettings()
    access = from_introspection({"agent_id": "cli", "tier": "owner", "scopes": ["brain:admin"]})
    assert access is not None

    async def go() -> str:
        driver = AsyncGraphDatabase.driver(s.neo4j_uri, auth=(s.neo4j_user, s.neo4j_secret()))
        try:
            reader = Neo4jReader(driver, s.neo4j_database)
            rows = await reader.index_rows(
                access, index_note.normalize_domain(domain), index_note.MAX_ROWS
            )
            return index_note.render(rows, max_tokens or s.index_max_tokens)["index"]
        finally:
            await driver.close()

    typer.echo(asyncio.run(go()))


@app.command()
def counts() -> None:
    """Print {notes, links, embedded, suggested} from the graph as JSON (read-only; used by the restore drill)."""
    settings = get_settings()

    async def go() -> None:
        graph = load_graph(settings)
        try:
            typer.echo(json.dumps(await graph.counts()))
        finally:
            await graph.close()

    try:
        asyncio.run(go())
    except IndexerError as e:
        raise _fail(str(e)) from e


@app.command("company-pointers")
def company_pointers_cmd() -> None:
    """Print, as JSON, pointers to the notes that may be offered to the company brain (item 30). Reads the graph only; sends
    nothing. Off unless BRAIN_COMPANY_LINK is on."""
    settings = get_settings()
    if not settings.company_link:
        raise _fail(company.OFF)

    async def go() -> None:
        graph = load_graph(settings)
        try:
            notes = await graph.business_notes()
            answers = company.load_answers(settings.company_answers)
            typer.echo(json.dumps(company.pointers(notes, answers), indent=2))
            for drive_id, why in company.kept_back(notes, answers):  # beside the list, never in it
                typer.echo(f"{why}: {drive_id}", err=True)
        finally:
            await graph.close()

    try:
        asyncio.run(go())
    except IndexerError as e:
        raise _fail(str(e)) from e


def _business_notes(settings: Any) -> list[dict[str, Any]]:
    async def go() -> list[dict[str, Any]]:
        graph = load_graph(settings)
        try:
            return await graph.business_notes()
        finally:
            await graph.close()

    try:
        return asyncio.run(go())
    except IndexerError as e:
        raise _fail(str(e)) from e


@app.command("company-review")
def company_review_cmd() -> None:
    """The marked notes you have not answered for yet, by title, the ones to look at twice first (item 30). Sends nothing."""
    settings = get_settings()
    notes = _business_notes(settings)
    waiting = company.to_ask(notes, company.load_answers(settings.company_answers))
    for note, doubtful in waiting:
        typer.echo(
            f"{'LOOK TWICE  ' if doubtful else ''}{note['drive_id']}  {note.get('title') or ''}"
        )
    typer.echo(f"{len(waiting)} to answer: brain company-decide <id> offer|keep")


@app.command("company-decide")
def company_decide_cmd(drive_id: str, answer: str) -> None:
    """Say `offer` or `keep` for one marked note. It holds until the note's title, summary or tags change."""
    settings = get_settings()
    note = next((n for n in _business_notes(settings) if str(n.get("drive_id")) == drive_id), None)
    if note is None:
        raise _fail("no Business note with that id")
    try:
        company.decide(settings.company_answers, note, answer)
    except ValueError as e:
        raise _fail(str(e)) from e
    typer.echo(f"{answer}: {note.get('title') or drive_id}")


@app.command()
def wipe(yes: bool = typer.Option(False, "--yes", help="Really drop the graph")) -> None:
    """Drop every node and edge the brain owns (the graph is derived: `brain rebuild` recreates it).

    Uses the same Cypher as `rebuild` (only brain-owned labels, never files). The indexer's state db is kept,
    so run `brain rebuild` next (with the indexer stopped); a wiped graph with a running indexer is NOT
    refilled until a rebuild."""
    if not yes:
        raise _fail(
            "refusing without --yes (this empties the graph; Drive and the state db are untouched)"
        )

    async def go() -> None:
        graph = load_graph(get_settings())
        try:
            await graph.clear_all()
            typer.echo("graph wiped")
        finally:
            await graph.close()

    try:
        asyncio.run(go())
    except IndexerError as e:
        raise _fail(str(e)) from e


SUGGEST_THRESHOLD = 0.85
SUGGEST_TOP_K = 3


@app.command("suggest-links")
def suggest_links(
    threshold: float = typer.Option(
        SUGGEST_THRESHOLD, min=0.0, max=1.0, help="Minimum cosine similarity"
    ),
    top_k: int = typer.Option(
        SUGGEST_TOP_K, min=1, max=20, help="Best neighbours considered per note"
    ),
    list_only: bool = typer.Option(False, "--list", help="Only print the current suggestions"),
    limit: int = typer.Option(50, min=1, max=1000, help="Rows to print"),
) -> None:
    """Find notes that look related but are not linked: SUGGESTED_LINK edges for YOUR review.

    Never asserted as a real relation: the edges are not traversed by neighbors/path/backlinks, and
    nothing is written to Drive. Needs BRAIN_EMBEDDINGS=ollama and notes already embedded."""
    configure_logging()
    settings = get_settings()

    async def go() -> None:
        graph = load_graph(settings)
        try:
            if not list_only:
                if settings.embeddings != "ollama":
                    raise IndexerError(
                        "set BRAIN_EMBEDDINGS=ollama (and let the indexer embed first)"
                    )
                n = await graph.suggest_links(threshold, top_k)
                typer.echo(f"{n} suggested links (score >= {threshold}, top {top_k} per note)")
            for r in await graph.list_suggestions(limit):
                typer.echo(
                    f"{r['score']:.3f}  {r['a_title']} [{r['a_domain']}]  <->  {r['b_title']} [{r['b_domain']}]"
                    f"\n        {r['a_path']}  |  {r['b_path']}"
                )
        finally:
            await graph.close()

    try:
        asyncio.run(go())
    except IndexerError as e:
        raise _fail(str(e)) from e


@app.command("link-suggest")
def link_suggest_cmd(
    propose: bool = typer.Option(
        False, "--propose", help="store the suggestions as proposals (BRAIN_PROPOSALS=1)"
    ),
) -> None:
    """W2-6: links worth adding, from pointers only, no model (BRAIN_LINK_SUGGEST=1). Prints ids and counts, never a title."""
    from neo4j import AsyncGraphDatabase

    from brain import link_suggest, proposals
    from brain.mcp.access import from_introspection
    from brain.mcp.config import BrainMcpSettings
    from brain.mcp.graph_view import MAX_EDGES
    from brain.mcp.reader import Neo4jReader
    from brain.service import open_drive

    if not link_suggest.enabled():
        raise _fail("link suggestions are off (BRAIN_LINK_SUGGEST=1)")
    settings, s = get_settings(), BrainMcpSettings()
    if propose and not (proposals.enabled() and settings.indexer_v2):
        raise _fail(
            "proposing needs BRAIN_PROPOSALS=1 and BRAIN_INDEXER_V2=1 (v2 reads related_to)"
        )
    access = from_introspection({"agent_id": "cli", "tier": "owner", "scopes": ["brain:admin"]})
    assert access is not None

    async def go() -> tuple[list[Any], dict[str, str]]:
        driver = AsyncGraphDatabase.driver(s.neo4j_uri, auth=(s.neo4j_user, s.neo4j_secret()))
        try:
            reader = Neo4jReader(driver, s.neo4j_database)
            notes = await reader.corpus(access)
            edges, _ = await reader.graph_edges(access, MAX_EDGES)
            stubs, _ = await reader.graph_stub_edges(access, MAX_EDGES)
        finally:
            await driver.close()
        found = link_suggest.suggest(notes, edges, stubs)
        done: dict[str, str] = {}
        if propose:
            db = proposals.proposals_path(settings.state_path)
            done = await link_suggest.propose(open_drive(settings), found, db)
        return found, done

    try:
        found, done = asyncio.run(go())
    except (IndexerError, AuthError) as e:
        raise _fail(str(e)) from e
    for x in found:
        typer.echo(f"{x.source} -> {x.target}  {x.score:g}  {', '.join(x.why)}")
    for note, what in sorted(done.items()):
        typer.echo(f"{note}  {what}")
    typer.echo(f"{len(found)} suggestions")


@app.command("read-bench")
def read_bench_cmd(repeat: int = 3) -> None:
    """W2-4b: time read_note per mode on 10 live notes, Drive fetch included. Read only; prints numbers, never an id or title."""
    from neo4j import AsyncGraphDatabase

    from brain.eval import live_read
    from brain.mcp.reader import Neo4jReader
    from brain.service import open_drive

    settings = get_settings()

    async def go() -> dict[str, Any]:
        driver = AsyncGraphDatabase.driver(
            settings.neo4j_uri,
            auth=(settings.neo4j_user, settings.neo4j_secret()),
            notifications_min_severity="OFF",
        )
        try:
            return await live_read.measure(Neo4jReader(driver), open_drive(settings), repeat)
        finally:
            await driver.close()

    try:
        typer.echo(live_read.table(asyncio.run(go())), nl=False)
    except (IndexerError, AuthError) as e:
        raise _fail(str(e)) from e


@app.command("doctor")
def doctor_cmd(days: int = 7, as_json: bool = typer.Option(False, "--json")) -> None:
    """What the Brain costs agents in tokens and whether it is used (from the local usage log, BRAIN_USAGE_LOG=1)."""
    from brain import doctor, findings
    from brain.mcp.config import BrainMcpSettings

    s = BrainMcpSettings()
    open_now = findings.counts(s.state_path)
    data = {**doctor.report(s.usage_db, days), "findings_open": open_now}
    shown = doctor.table(data) + (
        f"\n{findings.UNAVAILABLE}"
        if open_now is None
        else "".join(f"\nfindings {k}: {n}" for k, n in open_now.items())
    )
    typer.echo(json.dumps(data, indent=1) if as_json else shown)


@app.command("findings")
def findings_cmd(
    kind: str = typer.Option("", "--kind"),
    state: str = typer.Option("open", "--state"),
    dismiss: str = typer.Option(
        "", "--dismiss", help="finding id: hide it until its evidence changes"
    ),
) -> None:
    """The indexer's health findings (BRAIN_DETECTORS=1): list them, or dismiss one."""
    from brain import findings

    settings = get_settings()
    if dismiss:

        async def go() -> bool:
            db = await IndexerState.open(settings.state_path)
            try:
                return await db.dismiss_finding(dismiss)
            finally:
                await db.close()

        if not asyncio.run(go()):
            raise _fail("no open finding with that id")
        typer.echo("dismissed")
        return
    found = findings.read(settings.state_path, kind or None, state)
    if found is None:
        raise _fail(findings.UNAVAILABLE)
    for f in found:
        typer.echo(
            f"{f['id']}  {f['kind']:<16} {' '.join(f['notes'])}  since {f['first_seen'][:10]}"
        )


@app.command()
def status() -> None:
    """Local view: configuration, saved credentials, indexer state (no network)."""
    settings = get_settings()

    async def go() -> dict[str, object]:
        out: dict[str, object] = {"root_folder_id_set": bool(settings.root_folder_id)}
        try:
            sa = load_service_account(settings.google_sa_key_file)  # local parse, no network
            if sa is not None:
                out["credentials"] = f"service account {sa[1]}"
            else:
                out["credentials"] = "oauth present" if token_store(settings).load() else "missing"
        except AuthError as e:
            out["credentials"] = f"error: {e}"
        st = await IndexerState.open(settings.state_path)
        try:
            out["page_token"] = await st.get("page_token")
            out["notes_indexed"] = len(await st.all_files())
            out["folders"] = len(await st.folders())
        finally:
            await st.close()
        return out

    typer.echo(json.dumps(asyncio.run(go()), indent=2))


if __name__ == "__main__":
    app()
