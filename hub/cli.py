"""`hub` CLI: init, agent create/list/revoke, token rotate. Run: `uv run python -m hub ...`.

Plaintext tokens are printed once, to stdout, and never stored.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

from hub.agents import alias as alias_mod
from hub.agents import brain_defaults, personas, service
from hub.agents import rename as rename_mod
from hub.agents.service import AgentError
from hub.auth import scopes as sc
from hub.config import get_settings
from hub.db.conn import Database
from hub.db.migrate import migrate, seed
from hub.gates import service as gates
from hub.messages import forward, roles
from hub.oauth import families, slots
from hub.rooms.errors import HubError

app = typer.Typer(help="Agent Hub admin CLI", no_args_is_help=True)
agent_app = typer.Typer(help="Manage agents", no_args_is_help=True)
token_app = typer.Typer(help="Manage tokens", no_args_is_help=True)
app.add_typer(agent_app, name="agent")
os_pin_app = typer.Typer(
    help="The PIN for the Agent OS console (/os on the public host)", no_args_is_help=True
)
app.add_typer(token_app, name="token")
stats_app = typer.Typer(help="Measurements", no_args_is_help=True)
app.add_typer(stats_app, name="stats")
app.add_typer(os_pin_app, name="os-pin")
role_app = typer.Typer(help="Roles (<role>@ addresses)", no_args_is_help=True)
app.add_typer(role_app, name="role")
slot_app = typer.Typer(help="Cloud-agent slots (/a/<slug>/mcp)", no_args_is_help=True)
app.add_typer(slot_app, name="slot")
persona_app = typer.Typer(
    help="Named identities behind one connector (HUB_CHAT_KEYS)", no_args_is_help=True
)
app.add_typer(persona_app, name="persona")

gate_app = typer.Typer(help="Evidence gates (HUB_EVIDENCE_GATES)", no_args_is_help=True)
app.add_typer(gate_app, name="gate")

rule_app = typer.Typer(help="Rules (reminders every agent is given)", no_args_is_help=True)
app.add_typer(rule_app, name="rule")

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


@app.command("clock-ok")
def clock_ok_cmd(db: str | None = DbOption) -> None:
    """The time is right again: deleting, archiving and expiring go on, which a jumped clock had held for a day."""
    from hub import clockguard

    held = _run(db, clockguard.lift)
    typer.echo("lifted: it goes on with the next pass" if held else "nothing was held")


@app.command("digest")
def digest_cmd(
    since: str = typer.Option("24h", help="how far back: <hours>h or <days>d"),
    agent: str | None = typer.Option(None, "--agent"),
    team: str | None = typer.Option(None, "--team", help="team id or name"),
    db: str | None = DbOption,
) -> None:
    """The standup digest: per agent and team, done / doing / blocked, what waits for Ayman, last seen. Counts only."""
    from hub.delivery import digest
    from hub.rooms.errors import HubError

    async def go(d: Database) -> str:
        return (await digest.build(d, since=since, agent=agent, team=team))["text"]

    try:
        typer.echo(_run(db, go))
    except HubError as e:
        detail = (
            e.detail if isinstance(e.detail, str) else (e.detail or {}).get("message", "refused")
        )
        typer.echo(f"error: {detail}", err=True)
        raise typer.Exit(1) from e


def _main_checkout(repo: str) -> str:
    """The repository's own folder, also when `repo` is one of its worktrees (the deploy checkout, an engineer's): the parent of the
    shared .git directory. That is what a team's home folder is compared with."""
    got = subprocess.run(
        ["git", "-C", repo, "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True, timeout=10, check=False,
    )  # fmt: skip
    common = Path(got.stdout.strip())
    return str(
        (common.parent if got.returncode == 0 and common.name == ".git" else Path(repo)).resolve()
    )


@app.command("card")
def card(
    op: str = typer.Argument(..., help="new | bind"),
    value: str = typer.Argument(..., help="a title (new) or a card id (bind)"),
) -> None:
    """PIPELINE-TRUTH: create or bind the card of the branch you are on, as this session's own agent (also `hub-card`)."""
    from hub_teams.assets import hub_card

    raise typer.Exit(hub_card.main([op, value]))


@app.command("dispatch")
def dispatch(
    assignee: str = typer.Argument(..., help="the member to give it to"),
    title: str = typer.Argument(..., help="short title (max 60)"),
    spec: str = typer.Option(..., help="path of the spec file"),
    team: str = typer.Option("", help="team id (needed when you are in more than one)"),
    done_when: str = typer.Option(
        "", help="command or checkable condition (default: that line of the spec)"
    ),
    may_touch: str = typer.Option("", help="paths it may change (default: that line of the spec)"),
    return_format: str = typer.Option(
        "", help="what to send back (default: that line of the spec)"
    ),
) -> None:
    """PIPELINE-TRUTH E: dispatch = card. Creates the card and wakes the assignee, as this session's own agent."""
    from hub_teams.assets import hub_card

    given = {"done_when": done_when, "may_touch": may_touch, "return_format": return_format}
    raise typer.Exit(hub_card.dispatch(assignee, title, spec, team, given))


@app.command("pipeline-check-deploy")
def pipeline_check_deploy(
    repo: str = typer.Option(..., help="the git checkout the commits are in"),
    rev_range: str = typer.Option(..., "--range", help="<old sha>..<new sha>"),
    db: str | None = DbOption,
) -> None:
    """PIPELINE-TRUTH F (`prod.sh deploy`): exit 3 when the gate refuses a range with unlinked commits (it prints them)."""
    from hub.gates import service as gates
    from hub.teams import blocking, truth

    if not re.fullmatch(r"[0-9a-fA-F]{7,40}\.\.[0-9a-fA-F]{7,40}", rev_range):
        typer.echo("error: --range is <sha>..<sha>", err=True)
        raise typer.Exit(1)
    settings = get_settings()
    truth.ON, gates.ON = settings.pipeline_truth, settings.evidence_gates

    async def go(d: Database) -> dict[str, Any]:
        owner = await d.fetchone(
            "SELECT id FROM agents WHERE trust_tier='owner' AND revoked_at IS NULL ORDER BY id != 'ayman', created_at LIMIT 1"
        )
        return await blocking.deploy(d, None, owner["id"] if owner else "ayman", repo, rev_range)

    got = _run(db, go)
    if got["line"]:
        typer.echo(f"pipeline: {got['line']}")
    if got["block"]:
        raise typer.Exit(3)


@app.command("pipeline-refs")
def pipeline_refs(
    event: str = typer.Argument(..., help="merged | deployed"),
    repo: str = typer.Option(..., help="the git checkout the commits are in"),
    rev_range: str = typer.Option(
        ..., "--range", help="<old>..<new>: the commits that reached main or were deployed"
    ),
    db: str | None = DbOption,
) -> None:
    """RULES.md pipeline_hygiene: move the cards that commits name (post-merge git hook; `prod.sh deploy`). Prints ids only."""
    from hub.rules import hygiene

    if event not in hygiene.EVENTS or not re.fullmatch(
        r"[0-9a-fA-F]{7,40}\.\.[0-9a-fA-F]{7,40}", rev_range
    ):
        typer.echo("error: event is merged or deployed, --range is <sha>..<sha>", err=True)
        raise typer.Exit(1)
    sha = rev_range.rpartition("..")[2]

    def git(*args: str) -> str:
        out = subprocess.run(
            ["git", "-C", repo, *args], capture_output=True, text=True, timeout=30, check=False
        )
        if out.returncode != 0:
            typer.echo("error: git could not list that range", err=True)
            raise typer.Exit(1)
        return out.stdout

    messages = [
        m.strip() for m in git("log", "--format=%B%x00", "--max-count=500", rev_range).split("\0")
    ]
    messages = [m for m in messages if m]
    subjects = [m.splitlines()[0] for m in messages]
    fresh = set(git("rev-list", rev_range).split())
    reached = set(git("rev-list", sha).split())
    here = _main_checkout(repo)
    _pipeline(db)  # PIPELINE-DERIVE: the mover below must know which cards are not its to move

    async def go(d: Database) -> hygiene.Applied:
        return await hygiene.apply_refs(
            d, None, event, sha, subjects, here, messages=messages, fresh=fresh, reached=reached
        )

    done = _run(db, go)
    done.moved += _derive(db, after_deploy=event == "deployed")
    typer.echo(
        f"pipeline: {event} {sha[:12]}: {len(done.moved)} card(s) moved {' '.join(done.moved)}".rstrip()
    )
    if done.marked:
        typer.echo(f"pipeline: marked merged: {' '.join(done.marked)}")
    for line in done.skipped:
        typer.echo(f"pipeline: left alone {line}")


def _pipeline(db: str | None, deploy_dir: str = "", extra: str | None = None) -> None:
    """What the running hub is configured with, for a pipeline command run on its own."""
    from hub.teams import derive, truth

    settings = get_settings()
    truth.configure(
        settings.pipeline_truth,
        settings.pipeline_repos if extra is None else extra,
        Path(deploy_dir).expanduser()
        if deploy_dir
        else truth.deploy_dir_of(db or settings.db_path),
    )
    derive.ON = settings.pipeline_truth and settings.pipeline_derive


def _derive(db: str | None, after_deploy: bool = False) -> list[str]:
    """PIPELINE-DERIVE after a merge or a deploy: the cards git says have moved on. Nothing while the flag is off."""
    from hub.teams import derive

    _pipeline(db)
    if not derive.ON:
        return []
    return _run(db, lambda d: derive.run(d, after_deploy=after_deploy))


@app.command("pipeline-derive")
def pipeline_derive(db: str | None = DbOption) -> None:
    """PIPELINE-DERIVE: put every card where git says (`prod.sh` after a rollback)."""
    moved = _derive(db, after_deploy=True)
    typer.echo(f"pipeline: derived: {len(moved)} card(s) moved {' '.join(moved)}".rstrip())


@app.command("pipeline-replay")
def pipeline_replay(
    db: str | None = DbOption,
    deploy_dir: str = typer.Option("", help="the deployed checkout (default: beside the db)"),
    repos: str | None = typer.Option(None, help="extra repositories (default: HUB_PIPELINE_REPOS)"),
) -> None:
    """PIPELINE-DERIVE dry run: derive every card that ever had a branch and print it beside what happened. Moves nothing."""
    from hub.teams import derive

    _pipeline(db, deploy_dir, repos)
    moves = _run(db, derive.replay)
    typer.echo("| card | title | now | derived | held | why | in time order |")
    typer.echo("|---|---|---|---|---|---|---|")
    count = {"complete": 0, "held": 0, "wrong": 0, "left open": 0, "reopen": 0}
    for m, in_time in moves:
        title = m.card.title.replace("|", "/")[:50]
        typer.echo(
            f"| {m.card.id} | {title} | {m.card.state} | {m.to or '-'} | {m.held or '-'} | {m.why} | {in_time} |"
        )
        completes = m.to == "completed" and not m.held
        count["complete"] += completes and m.card.state == "completed"
        count["wrong"] += completes and m.card.state != "completed"  # nobody called that card done
        count["held"] += bool(m.held)
        count["left open"] += not completes and not m.held
        count["reopen"] += "reopens" in in_time
    typer.echo("")
    typer.echo(
        f"{len(moves)} cards with a branch: {count['complete']} derived complete (all closed by hand), {count['held']} held,"
        f" {count['wrong']} wrong, {count['left open']} not derived complete,"
        f" {count['reopen']} would have completed early and reopened"
    )


@app.command("cost")
def cost_cmd(
    card: str = typer.Argument("", help="a card id; without one, every card of the window"),
    collect: bool = typer.Option(False, "--collect", help="read the transcripts first"),
    days: int = typer.Option(7, min=1, max=90),
    report: str = typer.Option("", help="folder to write the weekly tables into"),
    transcripts: str = typer.Option("~/.claude/projects", help="Claude Code's transcripts"),
    db: str | None = DbOption,
) -> None:
    """SCRIPTS P0: tokens, turns and time per card, and the repeated tool-call shapes. Reads only; no model."""
    from datetime import timedelta

    from hub import cost

    hub_db = Path(db or get_settings().db_path).expanduser()
    store = cost.open_store(cost.store_path(hub_db))
    try:
        since = datetime.now(UTC) - timedelta(days=days)
        if collect:
            got = cost.collect(store, hub_db, Path(transcripts).expanduser(), days)
            typer.echo(
                f"cost: {got['sessions']} sessions, {got['calls']} turns, {got['on_a_card']} on a card"
            )
        titles = cost.read_board(hub_db).titles
        if report:
            out = Path(report).expanduser()
            out.mkdir(parents=True, exist_ok=True)
            week = "{}-W{:02d}".format(*datetime.now(UTC).isocalendar()[:2])
            (out / f"cards-{week}.md").write_text(cost.cards_table(store, titles, since) + "\n")
            (out / f"repeats-{week}.md").write_text(
                cost.repeats_table(cost.repeats(store, since), days)
            )
            typer.echo(f"cost: wrote {out}/cards-{week}.md and repeats-{week}.md")
        elif card:
            got_card = cost.card_cost(store, card)
            if got_card is None:
                typer.echo(f"cost: nothing recorded for {card}")
                raise typer.Exit(1)
            typer.echo(json.dumps({"title": titles.get(card, ""), **got_card}, indent=1))
        elif not collect:
            typer.echo(cost.cards_table(store, titles, since))
    finally:
        store.close()


@stats_app.command("comms")
def stats_comms(days: int = 7, db: str | None = DbOption) -> None:
    """Bytes per message read by agent and tool, and how long a message waits to be read, by agent kind (JSON)."""
    from hub.messages import stats

    async def go(d: Database) -> dict[str, Any]:
        return await stats.report(d, days)

    typer.echo(json.dumps(_run(db, go), indent=1))


@stats_app.command("history-once")
def stats_history_once(days: int = 7, db: str | None = DbOption) -> None:
    """What get_history left out, per day (UTC) and agent: texts, characters saved, how many were whole again within 5 minutes after
    all, and how many of those were asked for (by id or whole=true). Numbers only."""
    from hub.mcp import handed

    async def go(d: Database) -> list[dict[str, Any]]:
        return await handed.report(d, days)

    rows = _run(db, go)
    typer.echo(
        f"{'day':<11} {'agent':<32} {'left out':>8} {'chars saved':>11} {'again <5m':>9} {'asked':>6}"
    )
    for r in rows:
        typer.echo(
            f"{r['day']:<11} {r['agent']:<32} {r['left_out']:>8} {r['chars_saved']:>11} {r['again']:>9} {r['asked']:>6}"
        )
    if not rows:
        typer.echo(f"nothing was left out in the last {days} days")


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
        want = sorted(
            sc.TIER_MAX_SCOPES.get(tier, frozenset()) - {"agents:spawn"} - sc.BY_OWNER_ONLY
        )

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


@agent_app.command("muse-setup")
def agent_muse_setup(
    out: Path = typer.Option(
        None, help="access file (default ~/Documents/Muse-Halford-Hub-Access.md, mode 600)"
    ),
    webhook_url: str | None = typer.Option(
        None, help="https URL Muse listens on (host on HUB_WAKE_HTTP_HOSTS)"
    ),
    token_item: str | None = typer.Option(
        None, help="Keychain item holding the webhook secret (on HUB_WAKE_SECRET_ITEMS)"
    ),
    rotate: bool = typer.Option(
        False, "--rotate", help="issue a new token and rewrite the access file"
    ),
    db: str | None = DbOption,
) -> None:
    """Create `halford` (Meta Muse, external tier, hub:read + hub:send), join it to spectre-desk and agents-direct, optionally set
    its webhook doorbell, and write its token ONCE to the access file. The token is never printed."""
    from hub.agents import muse
    from hub.delivery.wake import WakePolicy

    s = get_settings()

    async def fn(d: Database) -> dict[str, Any]:
        return await muse.setup(
            d,
            out=out or muse.DEFAULT_OUT,
            webhook_url=webhook_url,
            token_item=token_item,
            rotate=rotate,
            policy=WakePolicy.from_lists(s.wake_http_hosts, s.wake_secret_items),
        )

    for k, v in _run(db, fn).items():
        typer.echo(f"{k}: {v}")


@agent_app.command("email-ring-test")
def agent_email_ring_test(
    to: str | None = typer.Option(
        None,
        help="address on HUB_EMAIL_RING_TO to ring (a real mail: it can start that agent's run)",
    ),
    first: bool = typer.Option(
        False, "--first", help="ring the first address of HUB_EMAIL_RING_TO in sorted order"
    ),
    name: str = typer.Option("smoke-test", help="the name in the subject `[HUB] ring <name>`"),
) -> None:
    """Send ONE ring mail through the configured sender (manual smoke test). Prints `sent` or `failed: <class>`; nothing else."""
    import asyncio

    from hub.delivery import email_ring
    from hub.delivery.wake import keychain_secret

    s = get_settings()
    pol = email_ring.EmailPolicy.from_env(s.email_ring_from, s.email_ring_to)
    if (to is None) == (not first):
        typer.echo("failed: say where to ring: --to ADDRESS or --first", err=True)
        raise typer.Exit(2)
    target = {"name": name, "to": to or (sorted(pol.recipients)[0] if pol.recipients else "")}
    try:
        addr = pol.check(target)
        email_ring.validate_target(target)
    except ValueError as e:
        typer.echo(f"failed: {e}")
        raise typer.Exit(1) from e
    typer.echo(
        f"ringing {addr} as `[HUB] ring {name} <time> #0`"
    )  # the address is printed before anything is sent
    password = keychain_secret(email_ring.KEYCHAIN_ITEM)
    if not password:
        typer.echo(f"failed: {email_ring.E_NO_PASSWORD} (Keychain item {email_ring.KEYCHAIN_ITEM})")
        raise typer.Exit(1)
    try:
        asyncio.run(
            asyncio.to_thread(
                email_ring.send_smtp, pol.sender, addr, name, password, datetime.now(UTC), 0
            )
        )  # smoke test: counter 0
    except Exception as e:  # reduced to a class: an SMTP error text can carry the login
        typer.echo(f"failed: {email_ring.classify(e)}")
        raise typer.Exit(1) from None
    typer.echo("sent")


@agent_app.command("email-ring-clear")
def agent_email_ring_clear(db: str | None = DbOption) -> None:
    """Lift the stop after a refused Gmail login (the hub sends no ring mail until the app password changes or this runs)."""
    from hub.delivery import email_ring

    async def fn(d: Database) -> None:
        async with d.write() as c:
            await c.execute("DELETE FROM hub_state WHERE key=?", (email_ring.AUTH_BLOCK_KEY,))

    _run(db, fn)
    typer.echo("email ring: login block cleared")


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


@agent_app.command("rename")
def agent_rename(agent_id: str, shown: str, db: str | None = DbOption) -> None:
    """Change the SHOWN name of a connector agent (the shared claude.ai / ChatGPT door). Labels only: identity and grants stay."""

    async def fn(d: Database) -> str:
        return await service.rename_connector(d, "system-cli", agent_id, shown)

    typer.echo(
        f"renamed: {_run(db, fn)}"
    )  # an AgentError is "error: ..." and exit 1, like every agent command


@agent_app.command("inbox")
def agent_inbox(
    agent_id: str,
    to: str | None = typer.Option(None, "--to", help="this agent reads what is sent here"),
    send_only: bool = typer.Option(False, "--send-only", help="nobody reads it: tell the sender"),
    db: str | None = DbOption,
) -> None:
    """Who reads what is sent to an agent. With neither option: it reads its own again."""

    async def fn(d: Database) -> str:
        try:
            await forward.set_inbox(d, "system-cli", agent_id, to, send_only)
        except forward.ForwardError as e:
            raise service.AgentError(422, "invalid_inbox", str(e)) from None
        return f"{agent_id}: inbox_to={to or '-'} send_only={send_only}"

    typer.echo(_run(db, fn))


@agent_app.command("wake")
def agent_wake(
    agent_id: str,
    clear: bool = typer.Option(False, "--clear", help="remove the agent's wake configuration"),
    email_to: str | None = typer.Option(
        None, help="set an email wake: ring this address (on HUB_EMAIL_RING_TO)"
    ),
    name: str | None = typer.Option(
        None,
        help="with --email-to: the name in the subject `[HUB] ring <name>` (default: the agent id)",
    ),
    min_interval: int = typer.Option(60, help="with --email-to: seconds between rings (floor 30)"),
    db: str | None = DbOption,
) -> None:
    """Stop the hub ringing an agent (--clear, a stale tmux/resume wake), or set its email doorbell (--email-to). Exit 2 if refused.
    A session in a tmux pane registers its own wake again at its next start (startup, resume, compact, clear); one outside tmux has
    none until it is set."""
    if clear == (email_to is not None):
        typer.echo("error: say what to do: --clear or --email-to ADDRESS", err=True)
        raise typer.Exit(2)
    wake = None
    if email_to is not None:
        wake = {
            "type": "email",
            "min_interval_s": min_interval,
            "target": {"name": name or agent_id, "to": email_to},
        }
    s = get_settings()

    async def fn(d: Database) -> None:
        from hub.delivery.email_ring import EmailPolicy
        from hub.delivery.wake import WakePolicy

        policy = WakePolicy.from_lists(
            s.wake_http_hosts,
            s.wake_secret_items,
            EmailPolicy.from_env(s.email_ring_from, s.email_ring_to, s.email_ring_daily_cap),
        )
        await service.set_wake_for(d, "system-cli", agent_id, wake, policy=policy)

    try:
        _role_run(db, fn)  # a locked rule's refusal is a HubError: exit 2 too
    except typer.Exit as e:
        if e.exit_code == 1:
            raise typer.Exit(2) from e
        raise
    typer.echo(
        f"{agent_id}: wake cleared" if clear else f"{agent_id}: email wake set (to {email_to})"
    )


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
    yes: bool = typer.Option(
        False, "--yes", help="for hub:owner_view: grant after the sign-ins were read"
    ),
) -> None:
    """Add scopes to an agent (inside its tier's ceiling). Exit 2 if refused. A scope only the owner gives reaches every live
    sign-in of the agent, so they are listed first and `--yes` is needed."""
    if sc.BY_OWNER_ONLY & set(_scope_list(scopes)):
        live = _run(db, lambda d: families.sign_ins_of(d, agent_id))
        typer.echo(f"live sign-ins of {agent_id}, all of which would get it: {len(live)}")
        for s in live:
            typer.echo(
                f"  {s['app']} ({s['from']}) at {s['address']} · signed in {s['signed_in']} · last used {s['last_used'] or 'never'}"
            )
        if not yes:
            typer.echo("nothing granted. Read the list, then run the same command with --yes.")
            raise typer.Exit(2)
    _scope_cmd(agent_id, scopes, db, grant=True)


@agent_app.command("revoke-scope")
def agent_revoke_scope(
    agent_id: str,
    scopes: str = typer.Argument(..., help="comma-separated scopes to remove"),
    db: str | None = DbOption,
) -> None:
    """Remove scopes from an agent."""
    _scope_cmd(agent_id, scopes, db, grant=False)


def _role_name(raw: str) -> str:
    return raw.strip().lower().removesuffix("@")  # as the console takes it


def _role_run[T](db: str | None, fn: Callable[[Database], Awaitable[T]]) -> T:
    try:
        return _run(db, fn)
    except HubError as e:
        typer.echo(f"error: {e.detail}", err=True)
        raise typer.Exit(2) from e


@role_app.command("grant")
def role_grant(role: str, agent_id: str, db: str | None = DbOption) -> None:
    """Give an agent a role. Exit 2 if refused."""
    name = _role_name(role)

    async def fn(d: Database) -> None:
        await roles.grant_as(d, "system-cli", name, agent_id)

    _role_run(db, fn)
    typer.echo(f"{agent_id} holds {name}@")


@role_app.command("remove")
def role_remove(role: str, agent_id: str, db: str | None = DbOption) -> None:
    """Take a role back (also from a revoked agent)."""
    name = _role_name(role)

    async def fn(d: Database) -> bool:
        return await roles.remove_as(d, "system-cli", name, agent_id)

    if _role_run(db, fn):
        typer.echo(f"removed: {agent_id} no longer holds {name}@")
    else:
        typer.echo(f"nothing to change: {agent_id} does not hold {name}@")


@role_app.command("list")
def role_list(db: str | None = DbOption) -> None:
    """Roles, their holders and how many messages wait."""
    got = _role_run(db, roles.listing)
    if not got:
        typer.echo("no role has a holder")
    for r in got:
        holders = ", ".join(f"{h['agent']} ({h['presence']})" for h in r["holders"]) or "(nobody)"
        waiting = f"  [{r['queued']} waiting]" if r["queued"] else ""
        typer.echo(f"{r['role']:20} {holders}{waiting}")


@persona_app.command("add")
def persona_add(
    name: str,
    door: str = typer.Option(..., help="the connector agent it belongs to"),
    purpose: str = typer.Option("", help="one line, shown on its passport"),
    db: str | None = DbOption,
) -> None:
    """Register a persona behind a connector and print the line to paste into the chat's Instructions."""

    async def fn(d: Database) -> dict[str, Any]:
        return await personas.create(d, "system-cli", name, door, purpose or None)

    try:
        made = _run(db, fn)
    except personas.PersonaError as e:
        typer.echo(f"error: {e.message}", err=True)
        raise typer.Exit(2) from e
    typer.echo(f"created: {made['id']} (persona of {made['door']})")
    typer.echo("paste this into the chat, project, channel or gem Instructions:")
    typer.echo(made["snippet"])
    if not get_settings().chat_keys:
        typer.echo(
            "note: HUB_CHAT_KEYS is off here: personas do nothing until the hub runs with HUB_CHAT_KEYS=1"
        )


@persona_app.command("list")
def persona_list(db: str | None = DbOption) -> None:
    """Personas by connector."""
    got = _run(db, personas.listing)
    if not got:
        typer.echo("no personas")
        return
    for k in got:
        state = "active" if k["active"] else "revoked"
        typer.echo(
            f"{k['id']:24} {k['door_id']:28} {state:8} last used {k['last_used_at'] or 'never'}"
        )


@persona_app.command("rename")
def persona_rename(name: str, shown: str, db: str | None = DbOption) -> None:
    """Change the shown name; what the chat passes stays."""

    async def fn(d: Database) -> str:
        return await personas.rename(d, "system-cli", name, shown)

    try:
        typer.echo(f"renamed: {_run(db, fn)}")
    except personas.PersonaError as e:
        typer.echo(f"error: {e.message}", err=True)
        raise typer.Exit(2) from e


@persona_app.command("revoke")
def persona_revoke(name: str, db: str | None = DbOption) -> None:
    """The persona stops working and its identity is revoked."""

    async def fn(d: Database) -> None:
        await personas.revoke(d, "system-cli", name)

    try:
        _run(db, fn)
    except (personas.PersonaError, AgentError) as e:
        typer.echo(f"error: {e.message}", err=True)
        raise typer.Exit(2) from e
    typer.echo(f"revoked: {name}")


@gate_app.command("list")
def gate_list(db: str | None = DbOption) -> None:
    """Each gate, its mode and the agents set differently."""

    async def fn(d: Database) -> list[dict[str, Any]]:
        return await gates.overview(d, "")

    for g in _run(db, fn):
        others = ", ".join(f"{a['agent']}={a['mode']}" for a in g["agents"])
        typer.echo(f"{g['gate']:18} {g['mode']:8} {others}")


@gate_app.command("set")
def gate_set(
    gate: str,
    mode: str = typer.Argument(..., help="off | observe | enforce | inherit"),
    agent: str = typer.Option("", help="only this agent (default: everyone)"),
    db: str | None = DbOption,
) -> None:
    """Switch one gate, for everyone or one agent."""

    async def fn(d: Database) -> None:
        await gates.set_mode(d, "system-cli", gate, mode, agent)

    try:
        _run(db, fn)
    except gates.GateError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    typer.echo(f"{gate}: {mode} for {agent or 'everyone'}")


@rule_app.command("add")
def rule_add(
    name: str = typer.Argument(..., help="short name, a-z 0-9 -"),
    text: str = typer.Argument(..., help="the line agents are told (at most 500 characters)"),
    ruleset: str = typer.Option("default", help="the ruleset"),
    team: str = typer.Option("", help="only this team (default: everyone)"),
    agent: str = typer.Option("", help="only this agent"),
    locked: bool = typer.Option(False, help="lower layers cannot override it"),
    db: str | None = DbOption,
) -> None:
    """Add a custom reminder rule, for Everyone unless a team or an agent is named."""
    from hub.rooms.errors import HubError
    from hub.rules import service as rules_service

    if team and agent:
        typer.echo("error: --team or --agent, not both", err=True)
        raise typer.Exit(2)
    kind, sid = ("agent", agent) if agent else ("team", team) if team else ("all", "")
    body = {
        "scope_kind": kind,
        "scope_id": sid,
        "rule_key": f"custom:{name}",
        "value": text,
        "locked": locked,
    }

    async def fn(d: Database) -> dict[str, Any]:
        return await rules_service.add_rule(d, "system-cli", ruleset, body)

    try:
        made = _run(db, fn)
    except HubError as e:
        typer.echo(f"error: {e.detail}", err=True)
        raise typer.Exit(2) from e
    typer.echo(f"rule {made['id']}: custom:{name} for {sid or 'everyone'}")


def _connector_origin() -> str:
    """HUB_PUBLIC_BASE_URL's origin, '' when the public endpoint is not configured (then only the path is printed)."""
    from hub.public.app import PublicConfigError, public_origin

    try:
        return public_origin(get_settings())
    except PublicConfigError:
        return ""


def _say_no_origin(origin: str) -> None:
    if not origin:
        typer.echo("HUB_PUBLIC_BASE_URL is not set: put your public https origin before the path")


@slot_app.command("create")
def slot_create(
    name: str = typer.Argument("", help="the new cloud agent's name (not with --agent)"),
    kind: str = typer.Option("claude_app", help=" | ".join(slots.KINDS)),
    agent: str = typer.Option("", help="an agent that is already here: it gets the address"),
    db: str | None = DbOption,
) -> None:
    """Add a cloud agent: its own connector address, and its own identity at its first sign-in. With --agent the address is for one
    that is already here, beside the way it speaks today; only the console retires the old way. Exit 2 if refused."""

    async def fn(d: Database) -> dict[str, Any]:
        if agent:
            return await slots.create_for(d, "system-cli", agent)
        return await slots.create(d, "system-cli", name, kind)

    try:
        made = _run(db, fn)
    except slots.SlotError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    origin = _connector_origin()
    typer.echo(f"created: {made['slug']} ({made['kind']})")
    typer.echo(f"connector URL: {slots.connector_url(origin, made['slug'])}")
    _say_no_origin(origin)


@slot_app.command("list")
def slot_list(db: str | None = DbOption) -> None:
    """Cloud-agent slots, who is bound to each and its connector URL."""
    origin = _connector_origin()

    async def fn(d: Database) -> list[dict[str, Any]]:
        return await slots.listing(d, origin)

    got = _run(db, fn)
    if not got:
        typer.echo("no cloud-agent slots")
        return
    for s in got:
        if s["agent_id"] is None:
            who = "not signed in yet"
        else:
            who = s["agent_id"] if s["active"] else f"{s['agent_id']} (revoked)"
        move = f"  [move not finished: {s['words']}]" if s["moving"] else ""
        typer.echo(f"{s['slug']:31} {s['kind']:12} {who:24} {s['url']}{move}")
    _say_no_origin(origin)


@agent_app.command("set-id")
def agent_set_id(
    old: str = typer.Argument(..., metavar="OLD", help="the agent's id now"),
    new: str = typer.Argument(..., metavar="NEW", help="the id it gets; OLD stays as an alias"),
    db: str | None = DbOption,
) -> None:
    """Give an agent another id (back up first; restart the hub afterwards)."""

    async def fn(d: Database) -> dict[str, Any]:
        try:
            return await rename_mod.rename(d, "cli", old, new)
        except alias_mod.AliasError as e:
            raise AgentError(e.status, e.code, e.message) from e

    r = _run(db, fn)
    typer.echo(f"renamed {r['from']} -> {r['to']}: {r['rows']} rows; {r['from']} is now an alias")


@agent_app.command("alias")
def agent_alias(
    alias_name: str = typer.Argument(..., metavar="ALIAS", help="the short name"),
    agent_id: str | None = typer.Argument(None, help="the agent id it names (not with --remove)"),
    remove: bool = typer.Option(False, "--remove", help="delete the alias"),
    db: str | None = DbOption,
) -> None:
    """Give an agent a short name that works wherever an agent is named (dm, mentions, whois). `--remove` deletes it."""
    if remove == (agent_id is not None):
        typer.echo("error: give an agent id, or --remove (not both)", err=True)
        raise typer.Exit(2)

    async def fn(d: Database) -> dict[str, Any]:
        try:
            if remove:
                return await alias_mod.remove_alias(d, "cli", alias_name)
            assert agent_id is not None
            return await alias_mod.set_alias(d, "cli", alias_name, agent_id)
        except alias_mod.AliasError as e:
            raise AgentError(e.status, e.code, e.message) from e

    r = _run(db, fn)
    typer.echo(("removed: " if remove else "alias: ") + f"{r['alias']} -> {r['agent_id']}")


@agent_app.command("sync-brain-scopes")
def agent_sync_brain_scopes(
    contacts: bool = typer.Option(
        False, "--contacts", help="also set contact_policy=open on agents of an open kind"
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="print the diff, change nothing"),
    db: str | None = DbOption,
) -> None:
    """Bring the owner-approved connectors (public tier + OAuth grant) and spectre in line with the Brain defaults (content + the configured domains; personal/deen only for
    HUB_BRAIN_DEEN_AGENTS). Idempotent; prints the diff."""

    async def fn(d: Database) -> list[dict[str, Any]]:
        return await brain_defaults.sync(d, "cli", contacts=contacts, dry_run=dry_run)

    rows = _run(db, fn)
    for r in rows:
        typer.echo(
            f"{r['agent']}: +[{', '.join(r['added'])}] -[{', '.join(r['removed'])}]"
            + (f" contact {r['contact']}" if "contact" in r else "")
        )
    typer.echo(
        f"{len(rows)} agent(s) {'would change' if dry_run else 'changed'}"
        if rows
        else "already in line"
    )
    if rows and not dry_run:
        _clear_brain_cache()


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
