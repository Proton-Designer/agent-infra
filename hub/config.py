"""Hub settings, read from HUB_* environment variables (see .env.example)."""

import ipaddress
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="HUB_", env_file=".env", extra="ignore")

    host: str = "127.0.0.1"
    port: int = 8700
    db_path: str = "data/hub.db"
    log_level: str = "INFO"
    wake_enabled: bool = True  # the wake dispatcher (docs/20 §8); caps always apply
    # E4: a ring whose tmux session is gone twice. "practice": written down; "on": the wake is taken away and registered anew
    wake_repair: Literal["practice", "on"] = "practice"
    wake_timezone: str = (
        "America/Chicago"  # quiet_hours without a `tz`, and every console clock (CONSOLE-TIME-CT)
    )
    # TASK-229: "07:30" sends Ayman the standup digest once a day at that local (host) time; empty = off
    digest_at: Annotated[str, Field(pattern=r"^(|([01]\d|2[0-3]):[0-5]\d)$")] = ""
    # UNREAD-ALARM: tell Ayman when a DM or @mention stays unread this long (0 = off), and probe reachability once a day.
    # hub_state `unread_alarm_mode` / `reach_check_mode` (off|shadow|on) override these without a restart
    unread_alarm: Literal["off", "shadow", "on"] = "on"
    unread_alarm_s: int = Field(default=900, ge=0)
    reach_check: Literal["off", "shadow", "on"] = "shadow"
    reach_check_at: Annotated[str, Field(pattern=r"^(|([01]\d|2[0-3]):[0-5]\d)$")] = "14:00"
    # TASK-232: presence from the Claude Code plugin's hook beacons, and a card for a long permission wait
    hook_presence: bool = False
    # TASK-228 (HUB_PEEK_HOOK): the plugin's hooks announce waiting messages. The plugin learns it from /v1/inbox/peek.
    peek_hook: bool = False
    # TASK-244 (HUB_ATTENTION): one dispatcher for what may interrupt Ayman; C1 defaults, all reversible
    attention: bool = False
    attention_budget: int = 8  # pushes a day
    attention_per_agent: int = 2  # of those, at most this many caused by any one agent
    attention_quiet: str = "23:00-07:00"
    attention_tz: str = ""  # empty = the hub's zone (wake_timezone)
    # written by scripts/heartbeat.sh when its alarm rings: recorded and counted once the hub is back
    heartbeat_alerts: str = "~/Library/Application Support/agent-infra/heartbeat/alerts"
    # TASK-234: escalate a message that stays unread (push, hook, team doorbell, restore, Ayman's card)
    wake_ladder: bool = False
    # HUB_TEAM_DEV_CHANNEL: team launchers add Claude Code's development-channel flag (off: no flag, no security prompt)
    team_dev_channel: bool = False
    # RM-6: teams (ids, comma-separated) whose owner or lead may put ONE member to sleep by command. Empty: nobody, ever
    sleep_command_teams: str = ""
    # NATIVE-FIRST: team launchers set Claude Code's own auto-compaction as a safety net at about this % of the context window,
    # above the team's managed compaction (0 = off)
    team_autocompact_pct: int = Field(default=0, ge=0, le=90)
    # NATIVE-FIRST: the PreCompact hook also asks the summary to keep the directive ids, open owner questions and the last
    # failing command
    compact_keep: bool = False
    # NATIVE-FIRST P3: a permission prompt waits this many minutes for Ayman's answer on his phone (no answer: terminal at the desk, denied when away)
    # (0 = off; needs HUB_ASK_OWNER=1)
    permission_ask_min: int = Field(default=0, ge=0, le=5)
    # NATIVE-FIRST P4: serve the hub procedures as MCP skills (names and descriptions only until one is used)
    mcp_skills: bool = False
    # TASK-237 (HUB_QUOTA_AWARE): hold and shorten delivery near the plan's usage limit
    quota_aware: bool = False
    # PLANS: the Claude accounts Home expects, "label=shown name" (label: "main", else the config folder's name). Never an address.
    plan_accounts: Annotated[list[str], NoDecode] = ["main=Plan 1", "claude-b=Plan 2"]
    # another machine may keep one of these accounts in a folder of another name: "other name=label", its readings count for it
    plan_account_aliases: Annotated[list[str], NoDecode] = []
    quota_lite_pct: float = 80.0  # 5-hour %: at or above this, only headers for what is not FULL
    quota_hold_pct: float = 90.0  # at or above this, new non-urgent requests wait for the reset
    reaper_interval_s: float = 60  # 0 disables the reaper loop
    token_rotate_days: int = (
        90  # #ops reminder for permanent-agent tokens older than this (0 = off)
    )
    token_rotation_check_interval_s: float = 3600  # 0 disables the check loop
    # TASK-098: nudge the `librarian` agent when a Brain review pass is due (every N hours when something changed, or at
    # >= N created/updated notes reported by the indexer). check interval 0 = off; pass_when_idle=True = also on a quiet timer.
    librarian_check_interval_s: float = 300
    librarian_pass_interval_h: float = 4
    librarian_early_changes: int = 10
    librarian_pass_when_idle: bool = False
    # TASK-227: HUB_LIBRARIAN_GATE=1 replaces the timer: a pass only with work, quota headroom, Ayman idle 1 h and no pass running
    librarian_gate: bool = False
    # item 15: teams whose finished cards' decisions go to the librarian (a comma-separated list); empty = off
    brain_decisions: str = ""
    librarian_dir: str = "~/.agent-infra/librarian"  # AGENT-HOMES: a startup question it is stopped at is listed in System
    librarian_usage_file: str = "~/.claude/usage-state.json"  # written by the statusline
    librarian_usage_stale_s: float = 3600  # older usage data = skip
    librarian_gate_log: str = (
        "~/.local/state/agent-hub/librarian-gate.json"  # `brain doctor` shows the last 10
    )
    librarian_updates_sender: str = "brain-indexer"  # only #brain-updates lines from this agent count (a forged line must not wake the Opus librarian)
    # Extra Host names accepted on /mcp besides loopback (DNS-rebinding protection), e.g. the
    # Tailscale Serve host. Comma-separated in HUB_MCP_ALLOWED_HOSTS; host names only, no scheme.
    # brain-mcp base URL and the file holding the brain SERVICE token: after a token/agent revoke the
    # hub tells brain-mcp to drop its introspection cache. Empty = off (cache TTL is 60 s).
    brain_mcp_url: str = ""
    brain_service_token_file: str = ""
    mcp_allowed_hosts: Annotated[list[str], NoDecode] = []
    # The PUBLIC endpoint (TASK-022): a separate ASGI app on its own loopback port, the only thing the
    # Tailscale Funnel forwards. Off by default. `public_base_url` is the https origin clients see
    # (no trailing slash); the MCP resource is `<base>/mcp`.
    public_enabled: bool = False
    public_port: int = 8720
    public_base_url: str = ""
    # this hub's machine on the tailnet: the one place its web address is written (links in messages, setup texts)
    tailnet_url: str = "https://mini.tail497910.ts.net:8443"
    public_authorization_servers: Annotated[
        list[str], NoDecode
    ] = []  # default: the base URL itself
    teams_fixtures: bool = False  # TASK-152: show the demo teams (fixtures) in the console until the teams service is installed
    public_oauth_enabled: bool = False  # TASK-023: the hub's own authorization server
    # TASK-095: Client ID Metadata Document URLs whose authorization requests are approved WITHOUT the owner (apps Ayman uses:
    # claude.ai, ChatGPT; Gemini/Perplexity ids are added when seen). Comma list in HUB_OAUTH_AUTO_APPROVE; set it EMPTY to
    # get the old behaviour (every connection waits in the Connections panel). Each one is audited (oauth.auto_approve)
    # and announced in #ops. Only https URLs; a host the hub cannot map to a connector kind is never auto-approved.
    # TASK-222: give a plain (/mcp) connector that shares an identity with a named /a/<slug> one an identity of its own, at start
    # and on every sign-in or refresh. OFF by default: it renames whoever talks over the plain connector, so Ayman picks the moment.
    oauth_split_shared: bool = False
    # CHAT-PERSONAS: several identities behind one cloud connector; a chat passes `persona` (a name) on each call
    chat_keys: bool = False
    # CLOUD-MEMBERS (item 14): a named cloud chat can be a member of an agent team, with the team tools on its connector
    cloud_members: bool = False
    # CHAT-NAMES (item 32): may an unnamed chat on a shared connector ask for a name of its own? off | ask (the owner's one tap)
    # | self (by itself: built, and used only on his word)
    chat_names: str = "ask"
    # CHAT-TIES (item 32 D): a chat recognised by the session field its app sends: per app off | watch | on, as
    # "chatgpt=watch,claude_app=watch". Empty = watch both (noted, no answer changes).
    chat_ties: str = ""
    # EVIDENCE-GATES: checks on agents' claims, each off | observe | enforce (console > Rules); everything here is off without it
    evidence_gates: bool = False
    # PIPELINE-TRUTH: hold the pipeline against git every 10 minutes (read-only git in the teams' folders)
    pipeline_truth: bool = False
    # PIPELINE-DERIVE: the hub moves cards itself from git (needs pipeline_truth)
    pipeline_derive: bool = False
    # LEFTOVERS: ask "Finished?" of a project with every card done, and about a member gone for days (hub/teams/leftovers.py)
    leftovers: bool = False
    # CARD-CLOCK: whoever a blocked card waits for is asked after a day, its lead after three; `shadow` only counts whom it would ask.
    # hub_state `blocked_clock_mode` overrides without a restart
    blocked_clock: Literal["off", "shadow", "on"] = "shadow"
    # item 27: "on" = only an alert of level "now" rings the phone or is said aloud; hub_state alert_levels_mode (Settings) wins
    alert_levels: Literal["off", "shadow", "on"] = "shadow"
    pipeline_repos: str = (
        ""  # extra repositories to watch, comma-separated paths (team folders are watched anyway)
    )
    oauth_auto_approve: Annotated[list[str], NoDecode] = [
        "https://claude.ai/oauth/mcp-oauth-client-metadata",
        "https://chatgpt.com/oauth/client.json",
    ]
    # TASK-121 (durable versions of last night's prod DB edits). Agent KINDS that start with contact_policy='open' instead of
    # contacts_only: the owner-approved cloud connectors and spectre (HUB_OPEN_CONTACT_KINDS, comma list; an explicit
    # contact_policy on create always wins; `hub agent sync-brain-scopes --contacts` aligns existing agents).
    open_contact_kinds: Annotated[list[str], NoDecode] = [
        "claude_app",
        "chatgpt",
        "gemini",
        "perplexity",
        "spectre",
    ]
    # Brain domains a public-tier agent is granted (brain:read_content + brain:read:<domain>) when an OAuth grant is approved and by
    # `hub agent sync-brain-scopes`: HUB_BRAIN_DOMAINS (comma list of top-level domains). Deen lives at `personal/deen` (TASK-163) and
    # stays restricted: `personal` never covers it (brain/mcp/access.py); only the agent ids in HUB_BRAIN_DEEN_AGENTS (prod:
    # oauth-claude-ai-cb7f,spectre) get the explicit `brain:read:personal/deen`. Default empty allow-list = nobody gets deen.
    brain_domains: Annotated[list[str], NoDecode] = [
        "business",
        "build",
        "inbox",
        "network",
        "personal",
        "projects",
        "research",
    ]
    brain_deen_agents: Annotated[list[str], NoDecode] = []
    # TASK-104: the console (/dashboard) and its PIN login (/os) are reachable on the PUBLIC host too (Ayman's request: a link
    # that works on any device). Nothing is served until a PIN is set (`hub os-pin set`); False = the public host never forwards it.
    os_public_enabled: bool = True
    public_rate_per_min: int = 60  # per agent, requests to the public endpoint
    # The public app has no legitimate direct local caller in production (only Funnel reaches it).
    # Off: loopback Host names are refused and a direct loopback peer is NOT exempt from the
    # failed-auth limiter, so a Funnel relay that ever lost its proxy headers gains nothing. Tests/dev only.
    public_allow_loopback: bool = False
    exposure_check_interval_s: int = (
        21600  # scripts/tailscale-expose.sh check, 0 = off (public endpoint only)
    )
    public_max_body_bytes: int = 65_536
    public_brain_url: str = (
        "http://127.0.0.1:8710/mcp"  # brain-mcp, proxied at /brain/mcp ("" = off)
    )
    # HTTP wakes (ntfy / routine) are admin-configured and limited to these: host names allowed as
    # targets and Keychain item names a routine wake may read. Empty (default) = no HTTP wakes.
    wake_http_hosts: Annotated[list[str], NoDecode] = []
    wake_secret_items: Annotated[list[str], NoDecode] = []
    # EMAIL-RING: the `email` wake type. FROM is the hub's own Gmail account (never Ayman's), TO is an exact-match allowlist of the
    # addresses a wake may name (`target.to`); empty = no email wakes. The app password is the Keychain item agent-hub-email-ring.
    email_ring_from: str = ""
    email_ring_to: Annotated[list[str], NoDecode] = []
    email_ring_daily_cap: int = 30
    ring_retry_schedule_s: str = (
        ""  # HUB_RING_RETRY_SCHEDULE_S, default "180,600,1200"; "0" = no retries
    )
    ring_retry_after_s: float | None = (
        None  # HUB_RING_RETRY_AFTER_S: the old single retry, a 1-step schedule
    )

    # The off-site alarm (hub/delivery/deadman.py): a message at the push service that rings his phone when the hub stops moving it,
    # at night too: his choice. Uses his ntfy wake
    deadman: Literal["off", "on"] = "off"

    # once a day: live projects against the notes of the Brain; at most one line a week in the daily digest (hub/brain/gaps.py)
    brain_gaps: Literal["off", "on", "librarian"] = "off"

    # what repeats opens a card (hub/machines/incidents.py): `on` opens it; anything else only says "would open" on the System page
    incident_cards: str = ""
    lesson_cards: str = (
        ""  # "on": on Mondays a kind of send-back seen twice gets a card; else "would open"
    )
    lesson_teams: str = (
        "agent-hub,agent-hub-2"  # the teams whose reviews count for it, by id, with commas
    )
    worse_cards: str = ""  # "on": a card too when a number of the daily line got worse (needs incident_cards on); else practice
    # B3: a test message to the hub's own receiver and back each hour. "on": misses only "would open"; "cards": a card too
    message_probe: str = ""

    # BRAIN + BOARD (hub/board.py). Each part off | shadow | on; the hub_state keys facts_mode, items_sender_mode, owners_mode,
    # collect_gmail_mode, collect_calendar_mode and trust_mode override without a restart
    facts: Literal["off", "shadow", "on"] = "off"  # what he says about himself and his ventures
    items_sender: Literal["off", "shadow", "on"] = (
        "off"  # notices about items; `on` also needs HUB_ATTENTION
    )
    items_push_titles: bool = (
        False  # event titles and places in a push (hosted ntfy.sh reads it): Ayman's decision
    )
    owners: Literal["off", "shadow", "on"] = "off"  # items that need judgement go to one agent
    # the new Board (docs/board/DESIGN.md): off | shadow (new tabs beside the present page) | on. hub_state `board_mode` overrides
    board: Literal["off", "shadow", "on"] = "off"
    collect_gmail: Literal["off", "shadow", "on"] = "off"
    collect_calendar: Literal["off", "shadow", "on"] = "off"
    collect_open_mail: bool = False  # may the body of a travel mail be read? Ayman's decision
    collect_calendars: Annotated[list[str], NoDecode] = ["primary"]
    collect_gmail_item: str = (
        "agent-hub-collect-gmail"  # Keychain items (docs/runbooks/collectors.md)
    )
    collect_calendar_item: str = "agent-hub-collect-calendar"
    # BOARD: the sorter and what it reads (hub/sources, docs/board/DESIGN.md). hub_state sorter_mode overrides without a restart
    sorter: Literal["off", "shadow", "on"] = "off"
    sorter_accounts: Annotated[list[str], NoDecode] = []  # config folders of Claude accounts
    sorter_claude: str = "claude"  # the CLI, best as an absolute path
    # IDEA-CHAIN, only cards from the scratch pad (docs/runbooks/idea-chain.md): one that stands still is rung again, given on,
    # then told to the owner; its wait on the owner is tried by another agent first. hub_state idea_chain_mode on|off overrides
    idea_chain: bool = False
    # item 44: teams, or single cards to try it with, whose started cards get a work folder and branch; empty = off
    card_folders: str = ""
    # item 41: a turn the model refused puts its card with the lead, with a button "Give it to another model" (a stand-in on this
    # machine until a provider is chosen: docs/runbooks/refusal-route.md). Off: nothing is read, kept or shown
    refusal_route: bool = False
    # item 40: get_history leaves out, once, the text a connection was just given (hub/mcp/handed.py); off = every message whole
    history_once: bool = True
    # item 40: a verdict the hub also DMs to the card's holder (CHANGES: or the lead) counts and rings once; off = the card's line too
    verdict_once: bool = True
    # item 42: a change in review is also read by another model than its writer's (hub/teams/scope.py); by rule it always is
    scope_reader: Literal["off", "on"] = "off"
    scope_spec_folders: Annotated[
        list[str], NoDecode
    ] = []  # where a card's "Spec:" file may be, beside its repository
    drive_own_accounts: Annotated[list[str], NoDecode] = []  # the hub's own service account(s)
    # the folder of the Messages reader, the one program with Full Disk Access (docs/board/MINI-SETUP.md E)
    messages_reader: str = "/Library/agent-infra-messages"
    # what he ticked, for the command that he runs with sudo: it looks at this place and no other
    messages_wish: str = "~/Library/Application Support/agent-infra/messages-wish"

    @field_validator(
        "collect_calendars",
        "sorter_accounts",
        "scope_spec_folders",
        "plan_accounts",
        "plan_account_aliases",
        "drive_own_accounts",
        "mcp_allowed_hosts",
        "wake_http_hosts",
        "wake_secret_items",
        "email_ring_to",
        "public_authorization_servers",
        "oauth_auto_approve",
        "open_contact_kinds",
        "brain_domains",
        "brain_deen_agents",
        mode="before",
    )
    @classmethod
    def _split_hosts(cls, v: object) -> object:
        if isinstance(v, str):
            return [h.strip() for h in v.split(",") if h.strip()]
        return v

    @model_validator(mode="after")
    def _one_zone(self) -> "Settings":
        self.attention_tz = self.attention_tz or self.wake_timezone
        return self

    @field_validator("host")
    @classmethod
    def _loopback_only(cls, v: str) -> str:
        """CLAUDE.md: bind 127.0.0.1 only; Tailscale Serve / tunnel expose it."""
        if v == "localhost":
            return v
        try:
            if ipaddress.ip_address(v).is_loopback:
                return v
        except ValueError:
            pass
        raise ValueError(f"HUB_HOST must be a loopback address, got {v!r}")


def get_settings() -> Settings:
    return Settings()
