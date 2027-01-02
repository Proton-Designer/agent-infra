# A cloud agent as a team member

Switch: `HUB_CLOUD_MEMBERS=1` in `.env` (off by default; off, nothing below exists). A chat behind a shared connector also needs
`HUB_CHAT_KEYS=1`. Code: `hub/teams/cloud_members.py`. Test with a stand-in chat: `tests/mcp/test_cloud_members.py`.

## Add one

1. The chat has a name on the hub (`hub persona add <name> --door <connector agent>`) or an address of its own
   ([own-connections.md](own-connections.md)).
2. On the team's page (Agents, then the team): **Add a cloud chat** (it offers the chats that are in no team: one in two teams rests only when both are paused). Nothing is chosen for you; a whole connection, which is every chat of it without a
   name, stands at the end of the list. If the chat cannot take tasks and its connection can, your press gives that one chat the right; if
   the connection cannot, it is not added: connect the app again with "tasks" ticked. The API gives no rights. A chat taken out of the team keeps the right, never more than its connection has. Or with the owner token: `POST /v1/teams/<team>/members` with
   `{"agent_id": "<name>", "role_title": "Cloud engineer", "role_key": "engineer", "model": "opus", "parent_agent_id": "<the lead>"}`.
   Only the owner can, in every way a team gets members, and it leads nobody. A chat that later takes a name a team had kept for a
   member is none until the owner adds it. Its host is not told: there is no window to start. The team's pages show it like any member.
3. In the vendor's app, refresh the connector's tool list (an app reads it when the connector is added or refreshed).
4. To let the hub start sessions for it (ring, take a card, restart): the cloud switch in Settings, and a saved task as its wake.
   With the owner token, and only for a member you added: `PUT /v1/agents/<name>/wake` with
   `{"wake": {"type": "routine", "target": {"url": "<the task's API trigger>", "token_item": "<Keychain item of its token>"}}}`.
   The host must be on `HUB_WAKE_HTTP_HOSTS` and the item on `HUB_WAKE_SECRET_ITEMS`. A ring carries counts and ids, never words.
   Taken out of its team, or with the switch off, the saved task stays written down but starts nothing. Without it the chat works
   whenever it is open.

Take it out with `DELETE /v1/teams/<team>/members/<name>`. The agent stays, the tools go.

## Local member and cloud member

"Built" = by this switch. "Was there" = it worked for a cloud agent before. "Platform limit" = set by the vendor, source below.

| A local member can | A cloud member | State |
|---|---|---|
| Be in a team, with a role and a lead | The same, under its own name; it can have no reports | Built |
| See its team and the pipeline | `my_role`, `team_info`, `list_pipeline` | Built |
| Take a card | `move_task(in_progress)`, or `claim_task` on a card of its team that is its own or nobody's | Built (was: only cards sent in a DM) |
| Add, block and unblock cards; ask the owner | The same tools | Built |
| Get directives, ask and report on them | The same tools; creating one stays with a lead | Built |
| Own worktree | Each cloud session clones the repository afresh, so sessions never share files | Platform gives it [1][2] |
| Push to any branch its rules allow | The same. A saved task uses a `claude/...` branch unless its prompt names another; GitHub's branch rules are what really limits it | Platform default, not a limit [2] |
| Its commits are tied to the card by a git hook | It calls `bind_branch(task_id, repo, branch, commit)` after a push. In a repository the hub watches, the hub sees the commit arrive on main once its own checkout has it | Built; by a call, since the hook needs a hub token on the machine |
| Receipts for tests it ran (`ran:`) | None: they come from a hook on our machines. The reviewer runs the tests, or reads the CI | Not built: a receipt typed by the agent itself would prove nothing |
| Be rung at once in its running session | A saved task is started, or the running session gets one follow-up; ids only | Was there. The hub cannot type into an open claude.ai chat: platform limit |
| Hear every message in the team's room | It can read them all, and is rung when it is named or answered | On purpose: a ring may be a session, and sessions use the plan [1][2] |
| Ask for a review, get the verdict, fix, hand in again | The same: `move_task(review, reviewer=...)`, `update_task(verdict=...)` | Built (the verdict tool was there) |
| Review somebody else's card | The same | Built |
| Be restarted in its own session | `POST /v1/teams/<team>/members/<name>/restart` (owner or its lead) starts a fresh session on its newest open card. The old one is no longer rung | Built. Ending the old session: platform limit, the trigger only starts new ones [2]; a person archives it in the app |
| Find its handoff at the start | `whoami` and `briefing` carry `team_work`: its place, its open cards, each one's goal and next step; `handoff` and `ledger_read` give the rest | Built (was: told to write a handoff without having the tool) |
| Be found when it stops | A session that the hub started and that is silent for 2 hours: its card goes back to waiting and its lead is told | Was there |
| Write its handoff before compaction, by a hook | The cloud session compacts by itself and goes on from its summary. The hub is not told, so the handoff is asked for at each hand-in | Not built: a hook in the repository could run there [1], but it would need a hub token inside the session, which a cloud agent is not given |
| Have the rules at the start | `rules_text` in `whoami` and `briefing` | Was there |
| Be seen as busy, idle or down | Busy or idle when it used the hub in the last 15 minutes, else no state | Built; no window to look at |
| Have its plan use and context measured | Not per session. Cloud sessions count toward the same plan limits, and the hub starts none when the plan is nearly used up | Platform limit [1][2] |
| Have its permission prompts answered from the phone through the hub | No: a run that stops at a prompt is answered by opening that run in the Claude app | Platform limit [2] |
| Be paused with its team | Not rung except by Ayman, takes no card and has no team tools but `my_role`, `team_info`, `handoff`, `write_handoff` | Built |

Sources, read on 2027-01-02:
[1] https://code.claude.com/docs/en/claude-code-on-the-web
[2] https://code.claude.com/docs/en/routines (a research preview: its limits can change)

## What to know before you use it

- A name on a shared connector is a label, not a wall: every chat on that connector could name the member and read what it reads. A
  member that must be apart gets its own address.
- The connector lists the team tools for all its chats once one of them is a member. A call by another chat is refused (403).
- Restarting uses the limits of the cloud switch: 3 sessions at once, 10 starts an hour. A member's own old session is not counted.
