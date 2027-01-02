# Runbooks: index

| Runbook | What it is for |
|---|---|
| [idea-chain.md](idea-chain.md) | A scratch-pad note followed to "done": what `HUB_IDEA_CHAIN` turns on, how to stop it |
| [enable-v2.md](enable-v2.md) | Switching on Brain v2 and Comms v2: every flag, order, how to check, how to roll back |
| [production.md](production.md) | Mini under launchd: install, day to day, backups, secrets, Neo4j agent, hub-node install, daily self-test |
| [off-site-alarm.md](off-site-alarm.md) | Is the hub at work (`/readyz`), and the message that rings Ayman's phone when it is not: switch, planned pause, limits |
| [hub-key-isolation.md](hub-key-isolation.md) | Plan: the hub, its database and its keys under their own macOS user; the check that proves it |
| [tests-on-linux.md](tests-on-linux.md) | The whole test suite in a Linux cloud container: set-up, what is macOS only, undeclared skips |
| [drills.md](drills.md) | Resilience drills (Neo4j wipe/rebuild, reboot survival, backup restore), evidence files, dod-check rows |
| [demos.md](demos.md) | demo-phase3, demo-resume, oauth-smoke, outside-test: what each proves and what to do on FAIL |
| [macbook.md](macbook.md) | MacBook client setup and the "test it from outside" checklist |
| [remote-access.md](remote-access.md) | Private SSH/VNC/Neo4j access to the Mini over Tailscale |
| [control-center.md](control-center.md) | Console pages: Brain and Security (kill switches, audit) |
| [mini-worker.md](mini-worker.md) | **RETIRED** (TASK-133): the Agent SDK worker on #work-queue, and how to re-enable it |
| [claude-code-plugin.md](claude-code-plugin.md) | The agent-hub Claude Code plugin (sessions, wakes) |
| [phase1-demo.md](phase1-demo.md) | Phase 1 Done-when: two Claude Code sessions, one hub |
| [phase2-demo.md](phase2-demo.md) | Phase 2 Done-when: the Drive brain as a graph |
| [phase4-public-endpoint.md](phase4-public-endpoint.md) | The public MCP endpoint (Funnel, OAuth) |
| [refusal-route.md](refusal-route.md) | When the model refuses a task: who hears of it, the press "Give it to another model", and what Ayman would have to choose first |
| [news.md](news.md) | AI news: the three feeds, their sources, how to try them on past days |
| [cloud-members.md](cloud-members.md) | A named cloud chat as a member of an agent team: switch it on, and what it can do compared with a local member |
| [own-connections.md](own-connections.md) | Moving an agent from a shared connector to a connection of its own: ChatGPT, Gemini, claude.ai, step by step |
| [hybrid-search.md](hybrid-search.md) | Embeddings and hybrid brain search |
| [google-docs.md](google-docs.md) | Google Docs as brain notes |
| [brain-hub.md](brain-hub.md) | The Brain's reports to the hub (exact requests), the librarian's trigger, projects without a note |
| [brain-board.md](brain-board.md) | Facts, board, reminders, owners and taps: switches, order, what Ayman decides, limits |
| [collectors.md](collectors.md) | The hub reads Gmail and the calendar itself: sign-in, switches, limits |
| [email-bridge.md](email-bridge.md) | Email bridge for Spectre / Instinct |
| [slack-bridge.md](slack-bridge.md) | Slack two-way bridge for Spectre |
| [slack-doorbell.md](slack-doorbell.md) | Slack doorbell for Spectre |
| [slack-ring.md](slack-ring.md) | Spectre ring (Slack web session) |
| [agent-teams-host.md](agent-teams-host.md) | Agent teams, host side: provisioning engine, launcher, team-supervisor (restart, compaction, usage), hub-node `team_launch` |
| [linux-host.md](linux-host.md) | A Linux computer (also Windows with WSL2) as a host for agent teams: set-up script, tokens, services, logs |
| [duet-doorbell.md](duet-doorbell.md) | Duet doorbell: `github_comment` wake (PR comment), lapse alert |
| [wake-http.md](wake-http.md) | ntfy and routine wakes |
| [voice.md](voice.md) | Voice agents (ElevenLabs, Vapi, LiveKit, OpenAI Realtime): three-tool subset |
| [red-team.md](red-team.md) | Red-team checklist (planted injections) |
| [red-team-spectre.md](red-team-spectre.md) | Live red-team of Spectre and other agents; `--target`, `--as-task`, `--rescore` |
| [jarvis.md](jarvis.md) | Jarvis voice assistant on the Mini |
| [passports.md](passports.md) | Agent ID cards and verification numbers |
| [agents-direct.md](agents-direct.md) | #agents-direct, #brain-inbox, contact policies |
