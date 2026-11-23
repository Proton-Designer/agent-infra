"""`hub` CLI: init, agent create/list/revoke, token rotate. Run: `uv run python -m hub ...`.

Plaintext tokens are printed once, to stdout, and never stored.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import typer

from hub.agents import service
from hub.agents.service import AgentError
from hub.auth import scopes as sc
from hub.config import get_settings
from hub.db.conn import Database
from hub.db.migrate import migrate, seed

app = typer.Typer(help="Agent Hub admin CLI", no_args_is_help=True)
agent_app = typer.Typer(help="Manage agents", no_args_is_help=True)
token_app = typer.Typer(help="Manage tokens", no_args_is_help=True)
app.add_typer(agent_app, name="agent")
os_pin_app = typer.Typer(
    help="The PIN for the Agent OS console (/os on the public host)", no_args_is_help=True
)
app.add_typer(token_app, name="token")
app.add_typer(os_pin_app, name="os-pin")

DbOption = typer.Option(None, "--db", help="SQLite path (default: HUB_DB_PATH)")


def _run[T](
    db_path: str | None, fn: Callable[[Database], Awaitable[T]], *, init: bool = False
) -> T:
    path = db_path or get_settings().db_path

    async def go() -> T:
        if init and path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        db = await Database.open(path)
        try:
            await migrate(db)
            await seed(db)
            return await fn(db)
        finally:
            await db.close()

    try:
        return asyncio.run(go())
    except AgentError as e:
        typer.echo(f"error: {e.message}", err=True)
        raise typer.Exit(1) from e


def _show_token(agent_id: str, token: str, expires_at: str | None) -> None:
    typer.echo(f"agent:   {agent_id}")
    typer.echo(f"token:   {token}")
    typer.echo(f"expires: {expires_at or 'never'}")
    typer.echo("This token is shown once and is not stored; copy it now.")


def _clear_brain_cache() -> None:
    """Best effort: brain-mcp caches introspection for 60 s; tell it a token was revoked."""
    from hub.agents.brain_hook import from_settings

    from_settings(get_settings()).clear_sync()


@app.command()
def init(db: str | None = DbOption) -> None:
    """Create the db and the `ayman` owner with an admin token (printed once)."""

    async def fn(d: Database) -> None:
        if await d.fetchone("SELECT 1 FROM agents WHERE id='ayman'"):
            typer.echo("already initialised: `ayman` exists. Use `hub token rotate ayman`.")
            raise typer.Exit(1)
        c = await service.create_permanent(
            d,
            None,
            id="ayman",
            kind="human",
            tier="owner",
            scopes=sorted(sc.ALL_SCOPES),
            display_name="Ayman",
            allow_owner=True,
        )
        _show_token(c.id, c.token, None)

    _run(db, fn, init=True)


@agent_app.command("create")
def agent_create(
    agent_id: str,
    kind: str = typer.Option(..., help="claude_code | spectre | chatgpt | sdk_worker | ..."),
    tier: str = typer.Option("local", help="local | public | external"),
    scopes: str = typer.Option("", help="comma-separated; default = tier maximum minus spawn"),
    machine: str | None = None,
    display_name: str | None = None,
    db: str | None = DbOption,
) -> None:
    """Create a permanent agent and print its token once."""
    if scopes:
        want = [s.strip() for s in scopes.split(",") if s.strip()]
    else:
        want = sorted(sc.TIER_MAX_SCOPES.get(tier, frozenset()) - {"agents:spawn"})

    async def fn(d: Database) -> None:
        c = await service.create_permanent(
            d,
            "cli",
            id=agent_id,
            kind=kind,
            tier=tier,
            scopes=want,
            machine=machine,
            display_name=display_name,
        )
        _show_token(c.id, c.token, None)

    _run(db, fn)


@agent_app.command("list")
def agent_list(db: str | None = DbOption) -> None:
    """List active agents."""

    async def fn(d: Database) -> list[dict[str, Any]]:
        return await service.list_agents(d)

    for r in _run(db, fn):
        typer.echo(
            f"{r['id']:32} {r['kind']:12} {r['trust_tier']:9} {r['lifecycle']:10} {r['presence']['status']}"
        )


@agent_app.command("revoke")
def agent_revoke(agent_id: str, db: str | None = DbOption) -> None:
    """Revoke an agent, its tokens and its descendants."""

    async def fn(d: Database) -> list[str]:
        return await service.revoke(d, "cli", agent_id)

    typer.echo("revoked: " + ", ".join(_run(db, fn)))
    _clear_brain_cache()


def _scope_list(raw: str) -> list[str]:
    out = [x.strip() for x in raw.split(",") if x.strip()]
    if not out:
        typer.echo("error: give at least one scope", err=True)
        raise typer.Exit(2)
    return out


def _scope_cmd(agent_id: str, scopes: str, db: str | None, *, grant: bool) -> None:
    want = _scope_list(scopes)

    async def fn(d: Database) -> dict[str, Any]:
        return await service.change_scopes(d, "system-cli", agent_id, want, grant=grant)

    try:
        r = _run(db, fn)
    except typer.Exit as e:
        if e.exit_code == 1:  # AgentError (tier ceiling, unknown scope, no such agent): exit 2
            raise typer.Exit(2) from e
        raise
    verb = "granted" if grant else "removed"
    typer.echo(f"{verb}: {', '.join(r['changed']) or '(nothing to change)'}")
    typer.echo(f"{agent_id} now holds: {', '.join(r['scopes'])}")
    _clear_brain_cache()


@agent_app.command("grant")
def agent_grant(
    agent_id: str,
    scopes: str = typer.Argument(..., help="comma-separated scopes, e.g. hub:goals"),
    db: str | None = DbOption,
) -> None:
    """Add scopes to an agent (inside its tier's ceiling). Exit 2 if refused."""
    _scope_cmd(agent_id, scopes, db, grant=True)


@agent_app.command("revoke-scope")
def agent_revoke_scope(
    agent_id: str,
    scopes: str = typer.Argument(..., help="comma-separated scopes to remove"),
    db: str | None = DbOption,
) -> None:
    """Remove scopes from an agent."""
    _scope_cmd(agent_id, scopes, db, grant=False)


@app.command("dashboard-login")
def dashboard_login(hours: int = 12, db: str | None = DbOption) -> None:
    """Print a short-lived `ayman` token to paste at /dashboard/login (shown once)."""

    async def fn(d: Database) -> None:
        c = await service.issue_extra_token(d, "cli", "ayman", hours * 3600)
        _show_token(c.id, c.token, c.expires_at)
        typer.echo("Open http://127.0.0.1:8700/dashboard/login (or your Tailscale Serve URL).")

    _run(db, fn)


@token_app.command("rotate")
def token_rotate(agent_id: str, db: str | None = DbOption) -> None:
    """Revoke the agent's live tokens and print a fresh one once."""

    async def fn(d: Database) -> None:
        c = await service.rotate_token(d, "cli", agent_id)
        _show_token(c.id, c.token, c.expires_at)

    _run(db, fn)
    _clear_brain_cache()


if __name__ == "__main__":
    app()


@os_pin_app.command("set")
def os_pin_set(
    pin: str | None = typer.Option(
        None, "--pin", hidden=True, help="for tests; omit it: you are asked at a hidden prompt"
    ),
    db: str | None = DbOption,
) -> None:
    """Set (or change) the owner PIN: 4 to 8 digits, asked twice at a hidden prompt, stored as a scrypt hash."""
    from hub.os import pin as osp

    chosen = pin or typer.prompt("New PIN (6-8 digits)", hide_input=True, confirmation_prompt=True)

    async def fn(d: Database) -> None:
        try:
            await osp.set_pin(d, chosen.strip())
        except osp.PinError as e:
            typer.echo(f"error: {e}", err=True)
            raise typer.Exit(1) from e
        typer.echo(
            "PIN set. Open /os on the public host and sign in with it. Existing console sessions stay valid."
        )

    _run(db, fn)


@os_pin_app.command("clear")
def os_pin_clear(db: str | None = DbOption) -> None:
    """Remove the PIN: PIN login stops working until a new one is set."""
    from hub.os import pin as osp

    async def fn(d: Database) -> None:
        await osp.clear_pin(d)
        typer.echo("PIN removed: nobody can sign in at /os until `os-pin set`.")

    _run(db, fn)


@os_pin_app.command("status")
def os_pin_status(db: str | None = DbOption) -> None:
    """Is a PIN set, and how many failed tries are in the lockout window."""
    from hub.os import pin as osp

    async def fn(d: Database) -> None:
        row = await d.fetchone("SELECT updated_at FROM os_pin WHERE id=1")
        fails = await d.fetchone(
            "SELECT COUNT(*) AS n FROM os_attempts WHERE ok=0 AND at > ?", (osp._since(),)
        )
        typer.echo(
            f"PIN: {'set ' + row['updated_at'] if row else 'NOT set'}; failed tries in the last 10 min: {fails['n'] if fails else 0}"
        )

    _run(db, fn)
