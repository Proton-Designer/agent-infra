"""FastAPI app factory. Routers from other lanes are included here."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, Response
from starlette.middleware.gzip import GZipMiddleware

from hub import alive, board, claude_signin, clockguard, keeper_beat, machine_memory
from hub.agents import chat_ties, passport, personas, personas_requests
from hub.agents.brain_hook import from_settings as brain_hook
from hub.agents.personas_api import router as personas_router
from hub.agents.router import router as agents_router
from hub.auth.denials import Denials
from hub.auth.limiter import make_limiter
from hub.auth.rotation import rotation_loop
from hub.auth.router import router as auth_router
from hub.brain import decisions as brain_decisions
from hub.brain import gaps
from hub.bridges.start import start_email_bridge
from hub.config import Settings, get_settings
from hub.console import home as console_home
from hub.console.agents_router import router as console_agents_router
from hub.console.attachments_router import router as console_attachments_router
from hub.console.board_owners_router import router as console_board_owners_router
from hub.console.board_router import router as console_board_router
from hub.console.board_settings_router import router as console_board_settings_router
from hub.console.board_trial_router import router as console_board_trial_router
from hub.console.brain_graph_router import router as console_brain_graph_router
from hub.console.brain_health_router import router as console_brain_health_router
from hub.console.cc6_router import router as console_cc6_router
from hub.console.claude_router import router as console_claude_router
from hub.console.gates_router import router as console_gates_router
from hub.console.home_next_router import router as console_home_next_router
from hub.console.home_page import router as console_home_page_router
from hub.console.home_router import router as console_home_router
from hub.console.map_router import router as console_map_router
from hub.console.news_router import router as console_news_router
from hub.console.newtask_router import router as console_newtask_router
from hub.console.retention import retention_loop as chat_retention_loop
from hub.console.rooms_router import router as console_rooms_router
from hub.console.router import router as console_router
from hub.console.rules_router import router as console_rules_router
from hub.console.scratch_router import router as console_scratch_router
from hub.console.setup_router import router as console_setup_router
from hub.console.teams_router import router as console_teams_router
from hub.console.work_router import router as console_work_router
from hub.dashboard.assets import ConsoleStatic
from hub.dashboard.router import HERE as DASHBOARD_DIR
from hub.dashboard.router import router as dashboard_router
from hub.db import upkeep
from hub.db.conn import Database
from hub.db.migrate import migrate, seed
from hub.delivery import (
    deadman,
    digest,
    hook_presence,
    ladder,
    notices,
    plan,
    quota,
    ring_retry,
    signed_out,
    unread,
)
from hub.delivery.brain_notices import router as brain_notices_router
from hub.delivery.channel_state import router as channel_state_router
from hub.delivery.digest_api import router as digest_router
from hub.delivery.email_ring import EmailPolicy
from hub.delivery.handoffs import router as handoffs_router
from hub.delivery.inbox import router as inbox_router
from hub.delivery.librarian import librarian_loop
from hub.delivery.librarian_gate import Gate
from hub.delivery.notify import Notifier
from hub.delivery.presence import Presence
from hub.delivery.reaper import run_forever as reaper_loop
from hub.delivery.stream import router as stream_router
from hub.delivery.tasks import router as tasks_router
from hub.delivery.wake import NtfyPush, WakeDispatcher, WakePolicy
from hub.facts.api import router as facts_router
from hub.gates import service as gates
from hub.gates.api import evidence_router
from hub.gates.api import router as gates_router
from hub.goals.api import router as goals_router
from hub.limits.api import router as limits_router
from hub.logging import configure_logging
from hub.machines import incidents, message_probe
from hub.machines.api import router as machines_router
from hub.machines.away import AwayJobs
from hub.mcp import McpHub, board_tools
from hub.mcp import skills as mcp_skills
from hub.messages import attention, breaks, roles, system_posts
from hub.messages.api import router as messages_router
from hub.news import service as news_service
from hub.news.choose import ClaudeChooser
from hub.oauth import families as oauth_families
from hub.oauth import identity as oauth_identity
from hub.os.router import router as os_router
from hub.owners.api import router as owners_router
from hub.public.app import create_public_app, public_origin
from hub.public.exposure import start_exposure_watch
from hub.public.server import start as public_start
from hub.public.server import stop as public_stop
from hub.rooms.api import router as rooms_router
from hub.rules import service as rules
from hub.rules import tick as rules_tick
from hub.rules.api import router as rules_router
from hub.scratch import follow
from hub.scratch import service as scratch
from hub.scratch.router import ClaudeRouter
from hub.teams import ask_owner, blocked_clock, card_folders, cloud_members, derive, scope, truth
from hub.teams.api import router as teams_router
from hub.teams.binding_api import router as binding_router
from hub.teams.cards import router as cards_router
from hub.teams.ledger import router as ledger_router
from hub.teams.permission_asks import router as permission_asks_router
from hub.teams.sweep import sweep_loop as teams_sweep_loop
from hub.trust.api import router as trust_router
from ops import supervise

log = logging.getLogger("hub")


def librarian_gate_of(settings: Settings) -> Gate | None:
    if not settings.librarian_gate:
        return None
    return Gate(
        Path(settings.librarian_usage_file).expanduser(),
        Path(settings.librarian_gate_log).expanduser(),
        settings.librarian_usage_stale_s,
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level)
        if settings.db_path != ":memory:":
            Path(settings.db_path).parent.mkdir(parents=True, exist_ok=True)
        db = await Database.open(settings.db_path)
        await migrate(db)
        await seed(db)
        await rules.sync_catalog(db)
        try:  # verification numbers for agents that predate the passport (TASK-105); a failure must never stop the hub
            await passport.backfill(db)
        except Exception:
            log.exception("passport backfill failed: agents without a number show 'no number yet'")
        await oauth_identity.enforce(db, settings.oauth_split_shared)  # TASK-222
        app.state.db = db
        # every loop below is started with the longest silence it may keep (hub/alive.py)
        app.state.alive = alive.open_hub()
        said: set[asyncio.Task[None]] = (
            set()
        )  # held, or a task that is still posting could be collected

        def returned() -> (
            None
        ):  # a part stopped by itself: /readyz keeps its name, #ops hears that one did
            post = asyncio.create_task(system_posts.say_shared(db, app.state.notifier, "loop_returned"))  # fmt: skip
            said.add(post)
            post.add_done_callback(said.discard)

        app.state.alive.on_return = returned
        # a jumped clock: the loops below that delete, archive or expire hold back (hub/clockguard.py)
        app.state.clock_guard = clockguard.open_hub(db, app.state.notifier)
        presence = Presence(db, app.state.notifier)
        app.state.presence = presence
        await presence.reset()
        policy = WakePolicy.from_lists(
            settings.wake_http_hosts,
            settings.wake_secret_items,
            EmailPolicy.from_env(
                settings.email_ring_from, settings.email_ring_to, settings.email_ring_daily_cap
            ),
        )
        app.state.wake_policy = policy
        wake = WakeDispatcher(
            db,
            app.state.notifier,
            default_tz=settings.wake_timezone,
            policy=policy,
            repair_targets=settings.wake_repair == "on",
            retry_schedule=ring_retry.parse_schedule_or_default(
                settings.ring_retry_schedule_s, settings.ring_retry_after_s
            ),
        )
        app.state.wake = wake
        wake_task: asyncio.Task[None] | None = (
            alive.start("doorbells", 600, wake.run()) if settings.wake_enabled else None
        )
        email_task = start_email_bridge(app)
        exposure_task = start_exposure_watch(app)
        reaper: asyncio.Task[None] | None = None
        if settings.reaper_interval_s > 0:
            reaper = alive.start(
                "clean-up of ended sessions",
                max(600, 3 * settings.reaper_interval_s),
                reaper_loop(
                    db,
                    app.state.notifier,
                    presence,
                    settings.reaper_interval_s,
                    app.state.brain_cache.clear,
                ),
            )
        teams_sweep = alive.start("team sweep", 900, teams_sweep_loop(app.state))
        loop_breaks = alive.start("loop breaks", 600, breaks.loop(db, app.state))
        rules_task = alive.start("rules", 600, rules_tick.loop(app.state))
        # TASK-241: always on, so a question asked while the tool was offered still reaches its default
        asks = alive.start("questions to you", 600, ask_owner.loop(db, app.state))
        retention_task: asyncio.Task[None] | None = None
        if (
            settings.reaper_interval_s > 0
        ):  # TASK-187: the hourly chat retention sweep rides on the reaper's switch (tests turn both off)
            retention_task = alive.start("chat clean-up", 3 * 3600, chat_retention_loop(app.state))
        rotation: asyncio.Task[None] | None = None
        if settings.token_rotate_days > 0 and settings.token_rotation_check_interval_s > 0:
            rotation = alive.start(
                "token age check",
                max(600, 3 * settings.token_rotation_check_interval_s),
                rotation_loop(
                    db,
                    app.state.notifier,
                    settings.token_rotate_days,
                    settings.token_rotation_check_interval_s,
                ),
            )
        sign_ins: asyncio.Task[None] | None = None
        if settings.public_oauth_enabled and settings.reaper_interval_s > 0:
            sign_ins = alive.start(
                "connector sign-ins", 3 * 3600, oauth_families.loop(db, app.state.notifier)
            )
        librarian: asyncio.Task[None] | None = None
        if settings.librarian_check_interval_s > 0:
            librarian = alive.start(
                "librarian trigger",
                max(600, 3 * settings.librarian_check_interval_s),
                librarian_loop(
                    db,
                    app.state.notifier,
                    settings.librarian_pass_interval_h,
                    settings.librarian_early_changes,
                    settings.librarian_pass_when_idle,
                    settings.librarian_check_interval_s,
                    settings.librarian_updates_sender,
                    librarian_gate_of(settings),
                ),
            )
        morning: asyncio.Task[None] | None = None
        if settings.digest_at:
            morning = alive.start(
                "daily digest", 900, digest.daily_loop(db, app.state, settings.digest_at)
            )
        if not settings.hook_presence:
            await hook_presence.forget(db)  # nothing from an earlier run may colour presence
        rungs: asyncio.Task[None] | None = None
        if settings.wake_ladder:
            rungs = alive.start("repeat of unread messages", 600, ladder.loop(db))
        else:
            await ladder.forget(db)  # nothing from an earlier run rings or shows later
        watch = alive.start(  # UNREAD-ALARM: hub_state can switch it on without a restart, so it always runs
            "unread alarm",
            600,
            unread.loop(
                db,
                app.state.notifier,
                unread.Config(
                    settings.unread_alarm_s,
                    settings.unread_alarm,
                    settings.reach_check,
                    settings.reach_check_at,
                    settings.wake_timezone,
                ),
            ),
        )
        parts = board.build(settings, db, app.state.notifier, policy)
        app.state.board, app.state.facts, app.state.owners = parts, parts.facts, parts.owners
        app.state.pad = scratch.Pad(
            db,
            app.state,
            settings.sorter_accounts,
            lambda a: ClaudeRouter(settings.sorter_claude, a),
        )
        app.state.news = news_service.News(
            db,
            settings.sorter_accounts,
            lambda a: ClaudeChooser(settings.sorter_claude, a),
            settings.wake_timezone,
            board=lambda: settings.board,
        )
        quota.configure(settings.quota_lite_pct, settings.quota_hold_pct)
        plan.configure_aliases(settings.plan_account_aliases)
        quota_task: asyncio.Task[None] | None = None
        if settings.quota_aware:  # TASK-237: release what was held when its window resets
            quota_task = alive.start("usage limits", 600, quota.loop(db, app.state.notifier))
        else:
            await quota.switch_off(db, app.state.notifier)
        # TASK-242: always on, so what already waits for a role still goes out if the flag is turned off
        role_task = alive.start("messages to roles", 600, roles.loop(db, app.state))
        attention.LEVEL_DEFAULT = settings.alert_levels
        attention.configure(
            settings.attention,
            settings.attention_budget,
            settings.attention_quiet,
            settings.attention_tz,
            settings.attention_per_agent,
        )
        attention_task: asyncio.Task[None] | None = None
        if settings.attention:  # TASK-244
            attention_task = alive.start(
                "alerts to you",
                600,
                attention.loop(db, app.state.notifier, Path(settings.heartbeat_alerts)),
            )
        # NEEDS-SIGNAL: a dismissed system item that went away is forgotten, so its next occurrence shows
        episodes = alive.start(
            "dismissed notices", 900, console_home.episodes_loop(db, app.state, system_posts.OWNER)
        )
        # PIPELINE-TRUTH: the 10-minute sweep that holds the board against git
        truth.configure(
            settings.pipeline_truth,
            settings.pipeline_repos,
            truth.deploy_dir_of(settings.db_path),
        )
        derive.ON = settings.pipeline_truth and settings.pipeline_derive
        blocked_clock.MODE = settings.blocked_clock
        follow.DEFAULT = settings.idea_chain
        card_folders.configure(settings.card_folders)
        truth_task = (
            alive.start("board against git", 2700, truth.loop(db, app.state))
            if settings.pipeline_truth
            else None
        )
        scope_task = (  # item 42: what a change did that its card did not ask, for its lead only
            alive.start("scope of changes", 1800, scope.loop(db, settings))
            if settings.pipeline_truth
            else None
        )
        ground: list[asyncio.Task[None]] = []
        if settings.reaper_interval_s > 0:  # tests turn the background loops off with it
            parts.start()
            folder = Path(settings.db_path).parent if settings.db_path != ":memory:" else Path(".")
            ground = alive.start_ground(db, folder)
            # phase 7: what comes back gets a card (practice unless HUB_INCIDENT_CARDS=on)
            ground.append(alive.start("what repeats", 1800, incidents.loop(db, app.state)))
            ground.append(
                alive.start(
                    "database upkeep", 1800, upkeep.loop(db, app.state.denials), repair="none"
                )
            )
            # B3: off unless HUB_MESSAGE_PROBE=on; one message there and back each hour
            ground.append(alive.start("message probe", 7500, message_probe.loop(db, app.state), repair="none"))  # fmt: skip
            # a turn is one Haiku session at most, 2 minutes when it hangs
            ground.append(alive.start("scratch pad", 900, scratch.loop(app.state.pad)))
            # a source that does not answer is skipped; a turn that fails is ours
            ground.append(alive.start("AI news", 1800, news_service.loop(app.state.news)))
        if settings.reaper_interval_s > 0:
            # the hub cannot cure another program's silence by starting again
            ground.append(
                alive.start("keeper", 900, keeper_beat.loop(Path(settings.db_path)), repair="none")
            )
            ground.append(
                alive.start(
                    "memory of the macOS file-event service",
                    3 * 3600,
                    machine_memory.loop(app.state),
                    repair="none",  # its `top` can time out on a busy Mac: starting the hub again cures nothing
                )
            )
        app.state.brain_notes = gaps.GraphNotes()
        if settings.brain_gaps != "off":
            ground.append(
                alive.start(  # it asks brain-mcp, which has its own watcher
                    "projects against notes",
                    26 * 3600,
                    gaps.loop(
                        db,
                        app.state.brain_notes,
                        settings.wake_timezone,
                        tell=settings.brain_gaps == "on",  # librarian: no digest line
                    ),
                    outside=True,
                )
            )
        runs = str(Path(settings.db_path).parent.parent / "run")  # where ops/supervise.py writes
        dead_man = deadman.DeadMan(
            db,
            NtfyPush(db, policy),
            app.state.alive,
            on=settings.deadman == "on",
            tz=settings.wake_timezone,
            notifier=app.state.notifier,
            flapping=lambda: bool(supervise.flapping(runs, "hub")),
        )
        app.state.deadman = dead_man
        off_site = alive.start("off-site alarm", 600, dead_man.loop())
        log.info("hub starting", extra={"host": settings.host, "port": settings.port})
        public_server = None
        try:
            async with contextlib.AsyncExitStack() as stack:
                await stack.enter_async_context(app.state.mcp.run())
                if settings.public_enabled:
                    await stack.enter_async_context(app.state.public_mcp.run())
                    public_server = await public_start(app.state.public_app, settings.public_port)
                    alive.follow("public endpoint", public_server[1])
                    log.info("public endpoint", extra={"port": settings.public_port})
                await alive.note_start(
                    db, settings.db_path
                )  # the daily numbers: how long a start takes
                try:
                    yield
                finally:
                    app.state.alive.stopping = True  # before anything is asked to end
                    # first: parts that stop on purpose are no fault. What the push service holds stays there: a deploy is
                    # over long before it rings, and a hub that does not come back is what it is for
                    off_site.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await off_site
                    if public_server is not None:
                        await public_stop(*public_server)
        finally:
            # off_site again: a start that failed never came to the line above
            for task in (off_site, *ground):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if wake_task is not None:
                wake_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await wake_task
            await parts.stop()
            episodes.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await episodes
            if truth_task is not None:
                truth_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await truth_task
            if scope_task is not None:
                scope_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await scope_task
            role_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await role_task
            if quota_task is not None:
                quota_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await quota_task
            if exposure_task is not None:
                exposure_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await exposure_task
            if email_task is not None:
                email_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await email_task
            if morning is not None:
                morning.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await morning
            watch.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watch
            if rungs is not None:
                rungs.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await rungs
            if librarian is not None:
                librarian.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await librarian
            if rotation is not None:
                rotation.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await rotation
            if sign_ins is not None:
                sign_ins.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sign_ins
            asks.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asks
            if attention_task is not None:
                attention_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await attention_task
            rules_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await rules_task
            teams_sweep.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await teams_sweep
            loop_breaks.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop_breaks
            if retention_task is not None:
                retention_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await retention_task
            if reaper is not None:
                reaper.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reaper
            with contextlib.suppress(
                Exception
            ):  # the last counts; a full disk must not hold the stop
                await upkeep.settle(db, app.state.denials, every=True)
            await db.close()
            log.info("hub stopped")

    app = FastAPI(title="Agent Hub", lifespan=lifespan)
    app.state.settings = settings
    app.state.notifier = Notifier()
    app.state.signins = claude_signin.Attempts()  # memory only: a restart forgets them
    app.state.away = AwayJobs()  # as above
    app.state.brain_cache = brain_hook(settings)
    app.state.auth_limiter = make_limiter()
    app.state.denials = Denials()
    app.include_router(auth_router)
    app.include_router(agents_router)
    app.include_router(personas_router)  # CHAT-PERSONAS: 404 unless HUB_CHAT_KEYS=1
    gates.configure(settings.evidence_gates)
    app.include_router(binding_router)  # PIPELINE-TRUTH: 404 unless HUB_PIPELINE_TRUTH=1
    app.include_router(gates_router)  # EVIDENCE-GATES: 404 unless HUB_EVIDENCE_GATES=1
    app.include_router(evidence_router)
    app.include_router(console_gates_router)
    app.include_router(rooms_router, prefix="/v1")
    app.include_router(messages_router, prefix="/v1")
    app.include_router(limits_router, prefix="/v1")
    app.include_router(inbox_router)
    app.include_router(channel_state_router)
    app.include_router(handoffs_router)
    app.include_router(permission_asks_router)  # NATIVE-FIRST P3: 404 unless on
    app.include_router(ledger_router)
    app.include_router(rules_router)
    app.include_router(cards_router)  # W2-15: 404 unless BRAIN_CASE_CARDS=1
    app.include_router(digest_router)
    app.include_router(facts_router)  # BRAIN + BOARD: each 404 while its part is off
    app.include_router(owners_router)
    app.include_router(trust_router)
    app.include_router(brain_notices_router)
    app.include_router(gaps.router)
    app.include_router(deadman.router)
    app.include_router(hook_presence.router)
    app.include_router(signed_out.router)
    app.include_router(quota.router)
    app.include_router(plan.router)
    app.include_router(tasks_router)
    app.include_router(goals_router)
    app.include_router(teams_router)
    app.include_router(machines_router)
    app.include_router(stream_router)
    app.include_router(console_rooms_router)
    app.include_router(console_brain_graph_router)
    app.include_router(console_brain_health_router)
    app.include_router(console_rules_router)
    app.include_router(console_board_router)  # BRAIN + BOARD: his own session only
    app.include_router(console_board_owners_router)  # the new Board's Owners tab; 404 while off
    app.include_router(console_board_settings_router)
    app.include_router(console_board_trial_router)
    app.include_router(console_scratch_router)
    app.include_router(console_news_router)
    app.include_router(console_map_router)
    app.include_router(console_router)
    app.include_router(console_agents_router)
    app.include_router(console_cc6_router)
    app.include_router(console_setup_router)
    app.include_router(console_claude_router)  # Claude accounts: his own session only
    app.include_router(console_newtask_router)  # before: /work/tasks/new
    app.include_router(console_teams_router)
    app.include_router(console_home_next_router)  # the new Home; 404 while the Board is off
    app.include_router(console_home_router)
    app.include_router(console_home_page_router)
    app.include_router(console_attachments_router)
    app.include_router(console_work_router)
    app.include_router(dashboard_router)
    app.include_router(os_router)
    app.mount(
        "/dashboard/static",
        GZipMiddleware(ConsoleStatic(directory=DASHBOARD_DIR / "static"), minimum_size=1024),
        name="dashboard-static",
    )
    personas.configure(
        settings.chat_keys
    )  # before the tool sets are built: they carry persona or not
    personas_requests.configure(settings.chat_names)
    cloud_members.configure(settings.cloud_members)  # likewise
    notices.configure(settings.verdict_once)
    chat_ties.configure(settings.chat_ties)
    mcp_skills.configure(
        settings.mcp_skills
    )  # likewise: the skills extension is part of a tool set
    board_tools.configure(facts=settings.facts != "off", items=settings.owners != "off")
    brain_decisions.configure(settings.brain_decisions, settings.brain_gaps)
    app.state.mcp = McpHub(settings.mcp_allowed_hosts)
    app.state.mcp.mount(app)  # /mcp (Streamable HTTP); session managers start in the lifespan
    if settings.public_enabled:  # TASK-022: separate loopback port, reduced tools only
        host = urlsplit(public_origin(settings)).hostname or ""
        app.state.public_mcp = McpHub([*settings.mcp_allowed_hosts, host])
        app.state.public_app = create_public_app(app, settings, app.state.public_mcp)
    # Other lanes: add include_router lines here (ask eng1/lead).

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}  # the process answers, and no more: a deploy waits for this

    @app.get("/readyz")
    async def readyz(request: Request, response: Response) -> dict[str, Any]:
        """Is the hub at work? The last beats, from memory (hub/alive.py): nothing is written or read here, so a locked database
        cannot hold it up. Not on the public endpoint (hub/public/app.py serves its own few paths). The hub comes from the
        request: FastAPI keeps every endpoint function for good, and one that closes over `app` keeps that whole hub."""
        state = request.app.state
        out = state.alive.report()
        if out["late"]:
            response.status_code = 503
        return {**out, "off_site_alarm": state.deadman.says}

    return app


def _default_app() -> FastAPI:
    return create_app()


app = _default_app()
