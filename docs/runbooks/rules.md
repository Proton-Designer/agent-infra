# Rules

Ayman sets a rule once and it holds for every agent it covers, through every compaction. Rules are edited in the console
(**Rules**) or under `/v1/rules`. Only Ayman can see or change other agents' rules.

## The page
- **Presets.** A preset is a named set of rules. **Default** is always in force and cannot be deleted. Every other preset is a
  **mode**: it adds to or overrides Default while it is on. Deleting a mode deletes its rules and schedules too.
- **Active now.** Which mode is on, for whom (everyone or one team) and until when. **Switch to…** turns a mode on by hand,
  **Back to default** turns it off. The top bar shows a pill while any mode is on.
- **Edit** a preset to set rules per layer: Everyone, a platform, a team, one role in one team, a role in all teams, or one
  agent. Pick the layer in the **Rules for** bar above the rules (Everyone, Platforms, Teams, Roles, Agents; hover a name to see
  its id). A rule can be limited to a repo or a machine. "Effective for <agent>" shows what one agent is under right now and where each rule comes from.
- **Team roles.** Under **Teams**, pick a team to set a rule for its leads or its engineers only (shown as "agent-hub · Leads"). It follows
  the member's role in that team. **Roles you give in the Agents drawer also count**, for the "Roles (all teams)" layer only,
  not for one team's role.
- **Locked floors** and **Exceptions** (rules for one role or agent) are listed on the first page.
- **Agents → Details → Rules** shows one agent's rules, and whether it has loaded the current ones.
- Every change first says how many agents are affected, and nothing is written until you confirm: adding, changing or removing a
  rule or an exception, switching, saving or removing a schedule window, and deleting a preset. Switching and removing also say
  what starts or stops.

## Which value wins
1. The most specific rule: agent, then one team's role, role (all teams), team, platform, everyone.
2. At the same level, a mode beats Default; of two modes, the one switched on last; still equal, the stricter value.
3. A **locked** rule is a floor. Nothing can make the result looser than the strictest locked value, not even a more specific
   rule or a mode. A mode can make it stricter. A lock inside a mode counts only while that mode is on.

An agent in two teams gets the rules of both: if one team forbids subagents, it has none in either. This is intended. A locked
rule limited to a repo or machine also applies when the hub does not know the agent's repo or machine. The repo is what the
agent's own hook reports, so a repo condition is a convenience, not a security boundary.

Only Ayman can archive a team, change its members or change an agent's platform if that would drop a locked rule. Anyone else
gets 403, and a violation is recorded.

## Schedules and switching by hand
- A schedule turns a mode on for chosen weekdays between two times, for everyone or one team. Times are America/Chicago.
- An end earlier than the start runs past midnight, and the day is the day it **starts**: "Fri 23:00–08:00" ends Saturday
  morning. Start and end cannot be equal.
- Two enabled schedules for the same target may not overlap. Schedules for different targets may.
- A switch by hand wins until its end time, or until the next start or end of an enabled schedule for that target, whichever
  comes first. **Back to default** during a window holds until that window's next start or end.
- Switching one team does not end a mode that is on for everyone; both apply to that team.
- The hub checks schedules once a minute.

## What enforces what
Each rule shows how it is enforced **for that agent's platform**:

| Tier | What it means |
|---|---|
| Tools | The agent's tool call is refused. |
| Hub | The hub acts on it: moves cards, sends a reminder, records a violation or holds back its own wakes. It does not block anything the agent does. |
| Reminder | The agent is told, and nothing else. Nothing blocks it and nothing checks it. |
| n/a | The rule does not apply to this platform. |

| Rule | Claude Code | claude.ai, Gemini, Codex, other |
|---|---|---|
| No subagents, No push to main, No destructive git | Tools | Reminder |
| Keep task cards current, Tasks in flight, No wakes (quiet) | Hub | Hub |
| Compact at | Reminder | Reminder (claude.ai: n/a) |
| Commit as the owner, No questions to the owner, Notifying the owner, Report length, custom rules | Reminder | Reminder |

**No wakes (quiet).** While it is on for an agent, the hub does not wake it: no wake from the dispatcher, no doorbell, no
message pushed into a Claude Code session (a push starts a turn), and no GitHub reminder. Messages still arrive and stay
unread; what was held goes out once the rule lifts. Ayman's own words still get through: his pushes are delivered, and while
an unread message of his from the last 24 hours is waiting (a direct message, a mention, or a room the agent follows fully)
the agent is woken. The Slack bridge, which copies whole messages out, is not held by this rule. The agent is also told not to
wake others.

- **Claude Code** (plugin hook; provisioned team members have the same commands in their settings): the full rule block at every
  new context (start, clear, resume, compaction), only the change at the next prompt, and refusal of `Agent`, `Task`, `Workflow`
  and of pushes to main or destructive git. The git check reads the ordinary ways of running git. It is a guard rail, not a
  sandbox.
- **Other agents** read their rules from `whoami` and `briefing`.
- When an agent's rules change, it gets one system message, if it has read its rules in the last 14 days.
- **Team launch settings** also deny `Agent` and `Workflow` for a member forbidden subagents outside any mode. A mode is
  enforced by the hook only, for as long as it lasts.
- `HUB_RULES_HOOK=0` turns the session hook off.

## When the hub is down
- A session keeps its last answer, and its tool refusals still work.
- A new context gets the best block there is, labelled "last known, hub unreachable": this session's copy, else this identity's.
- A session that never got an answer gets only what provably covers it:
  - **any session** (also one with no hub identity): the locked rules of Default set for everyone or for the platform, with no
    condition (`locked-rules.json` in the hook state folder, replaced at every answer, kept at most 14 days);
  - **a session known to be an agent** (a provisioned team member or a fixed identity): that agent's own last copy, with its
    team, role and agent rules.
- So a team's lock never reaches an unrelated session, and a plain session with no identity is not held to a team rule while the
  hub is down. A lock you removed can still hold, for at most 14 days, in a session that cannot reach the hub.

## The task board follows git (`pipeline_hygiene`)
- A commit or merge on `main` moves cards to review; `scripts/prod.sh deploy` completes the cards of the deployed range.
- **A card names its work**: the assignee moves it to review with a note that says `branch @sha` (or sets that as the result
  reference). Only that hand-in counts: a sha in any other note moves nothing, and neither does a bare sha. While the card is in
  review (team home folder = the repository) it is marked "merged" when every named commit is on `main`, and completed when they
  are deployed.
- **A commit names a card**: its hub id in the subject, a `card: <id>` line in the message (use it in merge messages), or a
  `TASK-NNN` that the card's title **starts** with (only a started card of the team whose home folder is the repository).
- A backlog card moves only when a commit names its id. A blocked card never moves. A parked card moves only for a commit made after it
  was parked.
- A card in progress with no update for 2 hours, in a running team, whose assignee was active in the last 20 minutes, gets one
  reminder and one violation. Nothing is sent while the hub is paused.
- More cards in progress than "Tasks in flight" allows records a violation. The claim is not refused.
- Claude Code is also reminded at the next prompt after a turn that made commits and updated no card.

**Once, after the first deploy:** run `scripts/install-git-hooks.sh` in the main checkout (`--uninstall` removes the hooks), and
update the Claude Code plugin. The git hooks call the **deployed** code, never fail a git command, and leave a hook that is not
theirs in place.

## What is there from the start
- Default: keep task cards current (everyone); commit as the owner (everyone, locked); no subagents (team `agent-hub`, locked);
  compact at 55% (Claude Code).
- "Overnight build" (no questions to the owner, no subagents, compact at 50%) and "At work" (notify only if urgent). Their
  schedules are **off**; turn them on when you want them.

**To let `agent-hub` use subagents again:** Rules → Default → **Edit** → Teams → agent-hub → Whole team → remove "No subagents" → confirm.
The team's own setting follows. Then stop and start the team, because members already running keep their launch settings. Check that
no active mode (such as "Overnight build") still forbids it.

## Adding a rule to the catalog
A **custom rule** needs no code: add it on the page as free text. It is a reminder only.

A rule the system should understand is a code change:
1. Add an entry in `hub/rules/catalog.py`: key, title, description, value type, default, which direction is stricter, the
   sentence agents read, and the tier for each of the five platforms.
2. Only claim a tier you built. `tools` needs a refusal in the plugin hook (`gate_verdict` in `hub_hook.py`). `hub` needs hub
   code that reads the value (`rules.value(db, agent_id, key)`).
3. Add tests (`tests/rules/`, and `tests/claude_code/test_rules_hook.py` for a tool refusal), then deploy. The hub copies the
   catalog into the database when it starts.

## Troubleshooting
- **An agent shows old rules** ("Out of date" on its Rules tab). It picks up changes at its next prompt or new context. If it
  stays old: check the plugin is updated, `HUB_RULES_HOOK` is not `0`, and the session can reach the hub (`hook.log` in the hook
  state folder). Agents without the hook update only when they call `whoami` or `briefing`.
- **"Has not loaded them yet"**: that agent never asked.
- **A rule is not what you expect**: open "Effective for <agent>". It shows the winning layer and preset, and what it overrode.
- **A mode is on when you did not expect it, or off**: look at its schedule and at the end time under "Active now".
- **Violations** (on the Rules page, kept 30 days): `hook` is a tool call refused in a session; `hub` is a refused team change, a
  stale card or too many cards. The audit of rule changes is kept for a year (`GET /v1/rules/audit`).
- **Cards do not move**: check the hooks are installed in that checkout, the commit is on `main`, the card is named as above, and
  it is not blocked.
- **Prove it end to end** on a throwaway staging hub (about 8 minutes, never production): `scripts/rules-proof.sh`.
