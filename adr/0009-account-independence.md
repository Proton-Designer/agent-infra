# ADR 0009: Agents and state are independent of any one Claude (or vendor) account

Status: Accepted (2026-11-21)

## Context
Ayman runs his agents on one or more Claude Max accounts (sometimes two at once), across a Mac Mini and a MacBook. Accounts get switched when a 5-hour usage window runs out, when a second subscription is added, or when a machine is set up fresh. The whole point of the Brain and the Hub is a shared memory and bus that outlive any single session, so an account switch must never lose knowledge, identity or work in progress.

What is tied to a Claude account (Claude Code keeps it under the session's `CLAUDE_CONFIG_DIR`):
- conversation transcripts, so `claude --resume <id>` only works on the account that created the session
- the 5-hour and 7-day usage windows
- skills, settings, hooks, user-scope MCP servers, statusline, auto-memory
- claude.ai custom connectors and project knowledge (per account)

## Decision
1. **Identity is the hub token, never the account.** A permanent agent (`duet`, `mini-worker`) keeps its hub identity whichever account runs it. Session agents record the account they run on (config dir) as an attribute in their agent card, for wakes and usage routing, not as their identity.
2. **Durable state never lives in a transcript or account-scoped memory.** Knowledge goes in the Drive Brain; coordination in `hub.db`; code in git; team runs in their run folder (RESUME_PLAN, LANE, board). A fresh session on another account must be able to continue from these alone.
3. **Per-account configuration is reproducible.** `integrations/claude-code/` gets a setup script that, given a config dir, links the shared skills, statusline and hook scripts and registers the hub and brain MCP servers. A new account is `CLAUDE_CONFIG_DIR=~/.claude-b setup-account.sh` plus `/login`.
4. **Wakes know the account.** The `resume` wake (`claude -p --resume <id>`) must run with the session's own `CLAUDE_CONFIG_DIR`. `hub-node` stores it with the session agent, and falls back to starting a fresh session from the agent's RESUME_PLAN when the original account can't be used (window spent, logged out).
5. **Usage is per account.** The overnight-session usage gate reads usage per config dir; a spent window moves sessions to an account with headroom before it pauses anything (skill `references/accounts.md`). Later, the hub may show per-account usage on the dashboard and route `#work-queue` tasks to sessions on accounts with headroom.
6. **Cloud connectors are per account.** Each account that adds the public hub/brain connector gets its own `public`-tier identity (e.g. `claude-web-a`, `claude-web-b`), so tokens can be revoked independently.

## Alternatives considered
- **One account only:** simplest, but a spent window stops every agent, and switching later would strand transcripts and settings.
- **Sharing one `~/.claude` between accounts by swapping logins:** transcripts and usage files get mixed up and two sessions can collide. Rejected.

## Consequences
+ Running out of one account's window, adding a second account, or moving to a new machine loses no work.
+ Matches the "state on disk" rule the overnight-session skill already follows.
- A session moved to another account loses its conversational context: it continues from RESUME_PLAN/LANE, costing a fresh orientation read.
- Setup scripts must be kept in step with whatever is configured per account.
