"""VALUES (item 35): every value the hub keeps and shows, with its source, how old it may get, and what is said when it is older.

One list. A new table or `hub_state` key without a line here fails tests/hub/test_values.py, and one written at run time under a
name nobody listed is said on the System panel. So "shown for ever, updated by nobody" has to be chosen, in words.

The kinds:
    reading   written again and again by somebody; it ages. It has a limit, and `says` is what is shown past it.
    record    something that happened or was said; it stays true.
    setting   true until somebody changes it.
    derived   worked out from the others when asked for; it cannot be older than they are.
    inner     the hub's own bookmarks and secrets; no page shows them.

A reading's limit counts from the last write, and never from before the hub itself was at work again (a night the Mac slept is not
a value gone old). `told` readings past their limit become one line on the System panel; the others are only said where shown."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.db.conn import Database

KINDS = ("reading", "record", "setting", "derived", "inner")


@dataclass(frozen=True)
class Value:
    name: str  # plain words: Ayman may read it
    kind: str
    source: str  # who writes it
    keys: tuple[str, ...] = ()  # hub_state keys; one ending in ":", "." or "_" is a family
    tables: tuple[str, ...] = ()
    max_age: timedelta | None = None  # readings only
    says: str = ""  # readings only: what is said when it is older
    told: bool = False  # past its limit: a line on the System panel (the hub's own work, nobody else says it)
    live: Callable[[Database, Any], Awaitable[bool]] | None = None  # None: always expected


async def _truth_on(db: Database, state: Any) -> bool:
    return bool(getattr(state.settings, "pipeline_truth", False))


async def _derive_on(db: Database, state: Any) -> bool:
    from hub.teams import derive

    return bool(derive.ON)


async def _news_on(db: Database, state: Any) -> bool:
    news = getattr(state, "news", None)
    return bool(news) and await news.on()


def _m(minutes: float) -> timedelta:
    return timedelta(minutes=minutes)


VALUES: tuple[Value, ...] = (
    # ---- readings ---------------------------------------------------------------------------------------------------------
    Value(
        "the hub's own health figures",
        "reading",
        "hub/alive.py, every minute",
        keys=("alive_probe", "loop_lag", "slow_db"),
        max_age=_m(15),
        says="unknown",
        told=True,
    ),  # fmt: skip
    Value(
        "the look at the machines",
        "reading",
        "hub/machines/vitals.py, every sweep",
        keys=("vitals_swept",),
        max_age=_m(30),
        says="unknown",
        told=True,
    ),  # fmt: skip
    Value(
        "the watch on the clock",
        "reading",
        "hub/clockguard.py, every look",
        keys=("clock_hold",),
        max_age=_m(60),
        says="unknown",
        told=True,
    ),  # fmt: skip
    Value(
        "the board held against git",
        "reading",
        "hub/teams/truth.py, every 10 minutes",
        keys=("pipeline_truth",),
        max_age=_m(60),
        says="the board may be behind git",
        told=True,
        live=_truth_on,
    ),  # fmt: skip
    Value(
        "the cards moved by themselves",
        "reading",
        "hub/teams/derive.py, with the git sweep",
        keys=("pipeline_derive",),
        max_age=_m(60),
        says="cards may be in the wrong column",
        told=True,
        live=_derive_on,
    ),  # fmt: skip
    Value(
        "the AI news",
        "reading",
        "hub/news/service.py, every hour",
        keys=("news_fetched",),
        tables=("news_items",),
        max_age=_m(180),
        says="the day it was fetched",
        told=True,
        live=_news_on,
    ),  # fmt: skip
    Value(
        "the morning choice of news",
        "reading",
        "hub/news/service.py, once a morning, for each feed",
        keys=("news_day:",),
        max_age=_m(30 * 60),  # one choice a day, after 6 AM: six hours of room
        says="the list of an earlier morning",
        told=True,
        live=_news_on,
    ),  # fmt: skip
    Value(
        "who is at work",
        "reading",
        "each agent's heartbeat",
        tables=("presence",),
        max_age=_m(2),
        says="offline",
    ),
    Value(
        "the machines' load and services",
        "reading",
        "each machine's own report",
        tables=("machines",),
        keys=("machine_silent:", "service_down:"),
        max_age=_m(10),
        says="silent, last seen",
    ),  # fmt: skip
    Value(
        "the Claude plans",
        "reading",
        "the status line of a running Claude session",
        tables=("plan_readings", "plan_state"),
        max_age=_m(60),
        says="last known",
    ),  # fmt: skip
    Value(
        "an agent's context and use",
        "reading",
        "each agent's status line and hooks",
        tables=("agent_context", "agent_usage", "agent_beacons"),
        max_age=_m(30),
        says="last known",
    ),  # fmt: skip
    # ---- records ----------------------------------------------------------------------------------------------------------
    Value(
        "messages and rooms",
        "record",
        "whoever sends",
        tables=(
            "messages",
            "messages_fts",
            "messages_fts_config",
            "messages_fts_data",
            "messages_fts_docsize",
            "messages_fts_idx",
            "rooms",
            "members",
            "attachments",
            "message_reactions",
            "acks",
            "reaction_cursors",
            "receipt_events",
            "client_msgs",
            "comms_stats",
            "role_messages",
            "agent_turns",
            "outside_marks",
            "email_out",
            "email_seen",
            "slack_out",
            "slack_seen",
            "slack_state",
            "source_chats",
        ),
    ),  # fmt: skip
    Value(
        "tasks, cards and reviews",
        "record",
        "agents, leads and the git sweep",
        tables=(
            "tasks",
            "task_blockers",
            "task_handoffs",
            "task_ledger",
            "card_branches",
            "card_commits",
            "card_reviews",
            "card_second_reviews",
            "commit_agents",
            "pipeline_untracked",
            "evidence",
            "incident_cards",
            "blocker_passes",
            "refusals",
            "other_model_answers",
            "loop_breaks",
            "wake_log",
            "wake_held",
            "ladder_items",
            "ladder_doorbells",
            "gate_events",
            "quota_holds",
            "provision_runs",
            "librarian_state",
            "brain_decisions",
            "sleep_practice",
            "asleep",
        ),
        keys=(
            "shipped:",
            "handed:",
            "review-waiting:",
            "moved-tip:",
            "stale-active:",
            "backlog-list:",
            "backlog-seen:",
            "unheld:",
            "forgotten:",
            "unlinked-dead:",
            "chase:",
            "blocked-clock:",
            "parked:",
            "recorder:",
            "recorder-told:",
            "told:",
            "leftover:",
            "brain_blind:",
            "brain_decisions_since",
            "brain_gaps_taken",
            "card_folder:",
            "scope_check:",
            "slot_call:",
            "signed_out:",
            "backup_fail_told",
            "brain_gaps",
            "librarian_changes",
            "unread_alarm",
            "unread_silent",
            "unread_held",
            "reach_check",
            "digest_last_day",
            "deadman",
            "hub_start",
        ),
    ),  # fmt: skip
    Value(
        "goals and projects",
        "record",
        "Ayman and the project's people",
        tables=(
            "goals",
            "goal_assignees",
            "goal_deliveries",
            "goal_files",
            "goal_questions",
            "goal_reports",
            "project_changes",
            "project_info",
            "project_things",
        ),
    ),  # fmt: skip
    Value(
        "items and what is done with them",
        "record",
        "the sender, the sorter and Ayman",
        tables=(
            "items",
            "item_actions",
            "item_aliases",
            "item_changes",
            "item_outages",
            "item_outbox",
            "item_routes",
            "item_tombstones",
            "item_turns",
            "attention_items",
            "ui_acks",
            "owner_asks",
            "ask_details",
            "owner_taps",
            "scratch_notes",
            "scratch_routes",
            "sort_batches",
            "sort_queue",
            "sort_results",
            "news_picks",
            "page_visits",
        ),
        keys=("owner_view_lost:", "items_sender_stopped", "sorter_down", "sorter_alert"),
    ),  # fmt: skip
    Value(
        "facts",
        "record",
        "agents' `remember` and what Ayman says",
        tables=(
            "facts",
            "fact_aliases",
            "fact_card_sent",
            "fact_cards",
            "fact_changes",
            "fact_forgotten",
            "fact_history",
            "fact_questions",
            "fact_subjects",
            "fact_years",
        ),
    ),  # fmt: skip
    Value(
        "what the hub was told to learn",
        "record",
        "Ayman's corrections",
        tables=("sort_examples", "scratch_lessons"),
        keys=("sorter_rules", "sorter_examples"),
    ),  # fmt: skip
    Value(
        "the security record",
        "record",
        "the hub itself",
        tables=("audit_log", "rule_audit", "rule_violations"),
    ),
    # ---- settings ---------------------------------------------------------------------------------------------------------
    Value(
        "agents, teams and who may do what",
        "setting",
        "Ayman, leads and enrolment",
        tables=(
            "agents",
            "agent_aliases",
            "personas",
            "persona_requests",
            "teams",
            "team_members",
            "team_member_state",
            "team_files",
            "team_links",
            "roles",
            "role_holders",
            "domains",
            "domain_owners",
            "board_categories",
            "cloud_slots",
            "collectors",
            "pipeline_repos",
            "sources",
            "source_private",
            "chat_pins",
            "chat_ties",
            "sleep_settings",
            "gate_modes",
        ),
        keys=(
            "team_pause:",
            "manager_pause:",
            "paused",
            "chat_fields",
            "chat_ties",
            "cloud_node",
            "cloud_session_list",
            "imessage_hub",
        ),
    ),  # fmt: skip
    Value(
        "the rules in force",
        "setting",
        "Ayman",
        tables=(
            "rules",
            "rulesets",
            "rule_catalog",
            "rule_schedules",
            "rule_quiet_agents",
            "rule_activations",
            "rule_agent_state",
        ),
    ),  # fmt: skip
    Value(
        "whether a chat history leaves out what was just given",
        "setting",
        "HUB_HISTORY_ONCE in prod.env",
    ),
    Value(
        "whether a verdict that came twice counts once",
        "setting",
        "HUB_VERDICT_ONCE in prod.env",
    ),
    Value(
        "the switches and choices",
        "setting",
        "Ayman, on the console",
        keys=(
            "alert_levels_mode",
            "blocker_pass_mode",
            "blocked_clock_mode",
            "board_mode",
            "board_keep_days",
            "collect_",
            "facts_mode",
            "facts_speakers",
            "home_style",
            "idea_chain_mode",
            "home_phone",
            "items_sender_mode",
            "items_quiet_push",
            "items_push_titles",
            "news_mode",
            "open_matched_mail",
            "owners_mode",
            "pipeline_derive_on",
            "pipeline_truth_since",
            "room_addressing_mode",
            "chat.",
            "scratch_delay_min",
            "sorter_mode",
            "sorter_account",
            "sorter_quiet_min",
            "trust_mode",
            "unread_alarm_mode",
            "cloud_sessions",
            "ring_bundle_s",
            "ring_bundle_s:",
            "ring_bundle_window",
            "ring_bundle_window:",
            "facts_shadow",
            "email_ring_auth_block",
        ),
    ),  # fmt: skip
    # ---- the hub's own ----------------------------------------------------------------------------------------------------
    Value(
        "sign-ins and tokens",
        "inner",
        "the sign-in pages and enrolment",
        tables=(
            "tokens",
            "oauth_clients",
            "oauth_grants",
            "oauth_refresh",
            "oauth_requests",
            "os_attempts",
            "os_pin",
        ),
        keys=("passport_secret",),
    ),  # fmt: skip
    Value(
        "the loops' bookmarks",
        "inner",
        "the loop that reads on from there",
        keys=(
            "board_replies_cursor",
            "board_facts_digest",
            "board_nightly",
            "board_seeded",
            "board_clash",
            "facts_cursor",
            "trust_cursor",
            "ladder_cursor",
            "news_day",
            "news_retry",
            "lessons:week",
            "sorter_process",
            "idea-chain:",
            "blocker-read:",
            "blocker-unread:",
            "history-once:",
            "collect_people",
            "wake_rings",
            "opened-inbox:",
            "displayed:",
            "channel:",
            "tools_list:",
            "tools_told:",
            "hub_state",
        ),
    ),  # fmt: skip
)


def entry(key: str) -> Value | None:
    """The line that covers this hub_state key: its own name, else the longest family it belongs to."""
    best, size = None, 0
    for v in VALUES:
        for k in v.keys:
            if (key == k or (k[-1] in ":._" and key.startswith(k))) and len(k) > size:
                best, size = v, len(k)
    return best


def _when(text: str | None) -> datetime | None:
    try:
        at = datetime.fromisoformat(text or "")
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


async def _written(db: Database, v: Value) -> datetime | None:
    """The newest write under this line's keys (readings that are told are kept in hub_state)."""
    found = []
    for key in v.keys:
        row = await db.fetchone("SELECT updated_at FROM hub_state WHERE key=?", (key,))
        if row and (at := _when(row["updated_at"])):
            found.append(at)
    return max(found, default=None)


async def old(
    db: Database, state: Any, now: datetime, since: datetime
) -> list[tuple[Value, datetime]]:
    """The told readings past their limit, with their last write. `since`: when the hub was last back at work. A value never
    written is not listed: a hub without that work has nothing to be old."""
    out = []
    for v in VALUES:
        if not v.told or v.max_age is None:
            continue
        at = await _written(db, v)
        if (
            at is None
            or now - max(at, since) <= v.max_age
            or (v.live and not await v.live(db, state))
        ):
            continue
        out.append((v, at))
    return out


async def unlisted(db: Database) -> list[str]:
    """Keys in hub_state that no line covers (a name built at run time)."""
    rows = await db.fetchall("SELECT key FROM hub_state")
    return sorted(r["key"] for r in rows if entry(r["key"]) is None)


def ago(at: datetime, now: datetime) -> str:
    minutes = max(0, int((now - at).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h" if minutes < 48 * 60 else f"{minutes // 1440} days"


async def panel_words(db: Database, state: Any, now: datetime, since: datetime) -> str:
    """The System panel's line, or "" when every value is in its age and listed."""
    aged = await old(db, state, now, since)
    names = [f"{v.name} ({ago(at, now)} old: {v.says})" for v, at in aged]
    strays = await unlisted(db)
    if strays:
        names.append(f"{len(strays)} stored value(s) nobody listed ({strays[0][:40]})")
    if not names:
        return ""
    return (
        "not up to date: "
        + "; ".join(names[:3])
        + (f"; and {len(names) - 3} more" if len(names) > 3 else "")
    )


# ---- values written into the code (item 9) ---------------------------------------------------------------------------------
# A name, a zone or a model written into hub/ is a value nobody can change from outside. Each is listed here with why it stays;
# one that is not listed fails tests/hub/test_values.py. (`setting`: this is the default of a setting. `kept`: on purpose.)
FIXED: tuple[tuple[str, tuple[str, ...], str, str], ...] = (
    ("America/Chicago", ("config.py",), "setting", "the default of HUB_WAKE_TIMEZONE, which HUB_ATTENTION_TZ follows"),
    ("https://mini.tail497910.ts.net:8443", ("config.py",), "setting", "the default of HUB_TAILNET_URL"),
    ("macbook", ("console/agents.py", "console/setup.py", "machines/service.py"), "kept",
     "the owner's laptop, enrolled under this machine name; another machine is there because it reports"),
    ("MacBook", ("console/agents.py", "console/setup.py", "machines/service.py"), "kept", "how that laptop is called on the pages"),
    ("macbook", ("console/teams_data.py",), "kept", "a made-up team of the sample data"),
    ("America/Chicago", ("collectors/config.py", "sorter/service.py", "items/sender.py", "messages/attention.py"), "setting",
     "a default that the setting replaces when the hub builds these parts"),
    ("America/Chicago", ("console/timefmt.py",), "kept", "the zone names that are written as CT"),
    ("America/", ("collectors/travel.py",), "kept", "the zones of airports: a table about the world, not a choice"),
    ("jarvis-orch", ("console/home_cmd.py", "agents/label.py"), "kept", "Ayman's one assistant, enrolled under this id"),
    ("jarvis", ("agents/label.py", "console/service.py", "console/teams_data.py", "teams/pipeline.py"), "kept",
     "Jarvis's own name and project, as enrolled"),
    ("librarian", ("config.py",), "setting", "a choice of HUB_BRAIN_GAPS: who is given the gaps"),
    ("librarian", ("agents/passport.py", "brain/decisions.py", "console/brain_graph_router.py", "console/cc6_router.py", "console/home.py",
                   "delivery/librarian.py", "delivery/librarian_gate.py", "machines/service.py"), "kept",
     "a fixed role: one librarian, enrolled under this id"),  # fmt: skip
    ("mini-worker", ("agents/passport.py", "agents/reach.py", "agents/service.py", "console/agents.py", "console/home.py",
                     "console/service.py"), "kept", "a fixed role, enrolled under this id"),  # fmt: skip
    ("spectre", ("agents/passport.py", "agents/reach.py", "agents/service.py", "bridges/", "config.py", "console/agents.py",
                 "console/rooms_view.py", "console/service.py", "console/teams_data.py", "messages/attachments.py",
                 "oauth/service.py", "teams/delivery.py"), "kept", "the Slack peer, one agent with its own bridge"),  # fmt: skip
    ("mini", ("console/", "machines/service.py", "messages/attachments.py", "teams/service.py"), "kept",
     "the one always-on host; another machine is named by a team's `host`"),
    ("mac-mini", ("console/agents.py",), "kept", "another spelling of the always-on host"),
    ("agent-hub", ("machines/incidents.py", "mcp/hub.py", "teams/backup_told.py", "teams/leftovers.py"), "kept",
     "the hub's own team: its lead hears of the hub's faults"),
    ("/Users/", ("console/teams_data.py",), "kept", "a pattern that reads paths, not a path"),
)  # fmt: skip
