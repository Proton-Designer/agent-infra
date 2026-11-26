"""`brain` CLI: auth, run, rebuild, status. Run with `uv run python -m brain ...`."""

from __future__ import annotations

import asyncio
import json
import logging
import sys

import typer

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
