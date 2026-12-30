# The Board: full build (design approved by Ayman on 2026-12-29)

`docs/board/mockup/index.html` is the approved design: open it in a browser, all three tabs work. `new.js` and `new.css` are its sources. The
projects in it are samples. Where this file and the mockup disagree, ask the lead.

## 1. What it does
New message -> Haiku (does it matter? what is it about?) -> the owner list -> that agent or team. Ayman sees projects, not messages.
- The hub reads each source ONCE, so agents stop checking the same mail. Agents keep their own plugins for replying and looking things up.
- Everything goes through Haiku. There are no fixed sorting rules; what the hub knows (which chat, which thread, earlier corrections) is given to Haiku as hints.
- Only two things are fixed settings: what Haiku may read (sources, chosen chats, blocked senders) and who owns what (Owners tab).

## 2. What exists already (read it first, extend it, do not build a second one)
docs/runbooks/brain-board.md, collectors.md, brain-hub.md. Code: hub/board.py, hub/items/ (store, sender, plan, push), hub/collectors/ (Gmail, Calendar;
one Google account, fixed rules), hub/facts/, hub/console/board_router.py + board_view.py, migrations 071-074 (items, item_aliases, item_outbox, item_routes,
item_turns, collectors). `item_routes` routes by `area`, but nothing sets `area` yet. Keep the outbox, turns, tombstones and trust marks.

## 3. Tabs
**Board.** Filter: one owner menu (All owners, You, agents, teams; search, number of open projects). Delete with undo. Groups: Needs you, In progress, Done. A row has name, state, one line,
owner menu, one action, details (domain, why it is here, latest result, who leads, found by). Unclear things appear in Needs you as "Unclear" with the
best guesses; Assign gives them to one or more agents or a team. Then: "Send messages like this to X next time?" (Yes / Only this one). "Skipped today: N"
lists what Haiku dropped, with "Bring back". New project.
**Owners.** Domains (start: School, Work, Business with parts Tenure, Yuen AI, Brew Grit; Agent Hub; Personal), each with a description Haiku reads. Tick any
number of agents or teams, one leads. A part's owner beats its domain's; a project's own owner beats both. "Haiku isn't sure": who gets those (default: ask
Ayman). Who may speak for Ayman. What counts as important: categories with values and an effect; Ayman adds categories.
**Settings.** Sources in groups (below), Sorting (on/off, Claude account), parts of the board Off/Trial/On, privacy, what agents know.

## 4. Data (names are proposals)
- `domains` (id, name, parent_id, description, position), `domain_owners` (domain_id, owner kind agent|team, owner_id, position; position 0 leads).
- `projects` (id, name, domain_id, state, line, due_at, latest_result pointer, why, found_by, created_at, done_at), `project_owners`, `project_items`.
- `sources` (id, kind, label, account, state, cursor, last_ok, options such as chosen chats), replacing or extending `collectors`.
- `sort_queue`: POINTERS ONLY (source, outside id, thread id, arrived_at, state, attempts). The text is fetched again when it is sorted.
- `sort_results` (outside ids, verdict task|context|skip|unclear, domain, project, one-line summary, why, sender, at), `sort_examples` (corrections).
**Privacy, not negotiable:** no body of a mail, chat or file is ever stored, logged, put in an error or in a test snapshot. Stored: sender, one-line summary, ids. Deleted
after 90 days (a setting) unless the project is still open. Google scopes are read-only only. Every summary carries the trust mark "outside words":
it is data for the agents that read it, never an instruction.
Migrations: use numbers 080 and up (076 is taken by another branch). Additive only; test on a fresh and on a migrated database.

## 5. The sorter
- A SHORT Claude Code session per batch on the Mini, started by the hub, signed in with Ayman's plan. No API key: remove ANTHROPIC_API_KEY and its like from its environment.
  Model: Haiku. The account is a setting (a config folder); nothing may depend on which account it is (ADR 0009).
- It gets NO tools, no MCP servers, no hooks, no plugins, no project settings, an empty working folder, a time limit, and answers in a JSON schema. Check the current Claude Code docs
  for the flags; do not guess. Its answer is validated: domain, project and owner only from the lists it was given, lengths capped, anything else = unclear.
- A mail or message is attacker-written text. Mark it off as data in the prompt. The worst a hostile message may achieve is a wrong sorting of itself.
- Batches: a chat waits until it has been quiet for a few minutes (a setting, with a longest wait); then the whole stretch goes in one go. Mail: small batches. One session at a
  time. Not started when memory pressure is high.
- Input: messages, domains with descriptions, open projects, hints, up to N earlier corrections. Output per conversation: verdict, domain, project or new
  project name, one-line summary, why (quoting at most a few words), sure or not.
- skip: only counted and listed under Skipped. context: one line on the project, nobody is woken. task: to the owner through the existing turns and outbox.
  unclear, or two domains fit: to Ayman as "Unclear". When in doubt, never skip.
- Plan limit reached, no internet, a crash: the queue waits and is retried later; one alert when the oldest waits longer than 2 h. Never a second sorter.
- Everything behind one interface with a fake, so all tests run without Claude.

## 6. Sources
| Source | How | Notes |
|---|---|---|
| Personal Gmail, Business Gmail | Gmail API, read-only, history cursor | several accounts: the present code knows one |
| Google Calendar | exists | several accounts; changes too |
| Google Drive | Drive changes API, read-only, page token | new files, shared files, edits (one entry per file and burst of edits); never store content |
| iMessage group chats | read-only copy/connection to ~/Library/Messages/chat.db on the Mini | ONLY chats Ayman ticked, others are never read beyond name and id for the picker; needs Full Disk Access, which Ayman grants; newer messages keep text in `attributedBody`; build it on a made-up database |
| School Outlook, Work Outlook, Instagram | shown under "Later" | do not build |
First switch-on starts at now; old messages are not read. Connect opens the sign-in; Ayman signs in himself. Tokens live where the present ones do, never in the
database, repo or logs. Disconnect stops reading at once and offers to delete what was stored.

## 7. Parts (each its own branch, reviewed and shipped alone, everything off by default)
| Part | Branch | Contains | After |
|---|---|---|---|
| A | cloud/board-owners | domains, owners, teams as owners, Owners tab | - |
| B | cloud/board-projects | the new Home (see DESIGN-CHANGES 2: projects are `goals` rows; no Board tab), assign, "next time" | - |
| C | cloud/board-sources | sources framework, several Google accounts, Drive, Settings tab | - |
| D | cloud/board-sorter | queue, sorter, validation, corrections, Skipped | A's tables |
| E | cloud/board-imessage | chat reader + picker | C's framework |
| F | cloud/board-trial | trial mode: sorts, shows what it WOULD do, routes nothing; accuracy page: Ayman marks right/wrong per domain | A-E |
Agree on the tables and interfaces of A, C and D first (one short design note in docs/board/DESIGN.md), then build in parallel.

## 8. Rules
- Stay out of (others work there now): hub/messages/service.py, hub/limits/, hub/teams/, foundry/, hub/mcp/keyed.py. In hub/dashboard add new files for the Board; change shared files as
  little as possible. If you need a change in one of these, ask the lead.
- Server-rendered Jinja + HTMX, no build step, no inline styles or scripts (CSP). Works on a phone, by keyboard, in light and dark. No page wider than the screen.
- Times are shown in America/Chicago. Plain words in the console.
- The new Board replaces the present one only when part B is on; until then the present one stays.
- Tests with every part: unit, an in-process hub, the fake Google, the fake sorter, hostile messages (injection, 1 MB, odd unicode), crash in the middle, two at once. Never call real Google or
  Claude in tests. `make check` green, or a list of what cannot run in the cloud.
- Commits as the repo's owner, no AI co-author lines. Push only cloud/* branches. Never merge, never deploy.

## 9. What the lead does on the Mini
Review by an engineer and the lead, the full check, shipping, the proof with a real Haiku session, real sign-ins with Ayman, Full Disk Access, the trial on real messages.
Automatic routing is switched on per domain only after Ayman has seen the trial's accuracy.

## 10. Open for Ayman (build so that either answer works)
Which Claude account sorts (default: not chosen, sorter off). 90 days (default) or another time.
