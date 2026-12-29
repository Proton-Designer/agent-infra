# Review 2: items 5, 6, 8, 9 (findings-B) and 20, 21 (findings-G)

Main `788d60bd`. PROVEN = I ran it. Both repro sets give the authors' counts, for the reasons stated.
My tests: `inv-B/tests/public/test_review_2_{connector,audit_blind,oauth,room_404}.py` (connector needs `HUB_COMMS_FORMAT=compact`, as live), `inv-G/tests/items/test_review_2_quiet.py`. 8 of 17 fail; each failure is a finding below.

## First: "no row in the audit log" does not mean "no call"
The audit wrapper sits *inside* argument validation (`hub/mcp/tools.py` `tool()`). PROVEN, each of these leaves **0 audit rows**: wrong argument name (`get_attachment(id=...)`), `send` text over 16,384 characters, `data` or `mentions` as a string, an unknown tool name, a body over 64 KB (413), an empty `read_inbox`. A bad or expired token does leave a row.
So evidence points 2 and 3 say "no call reached a tool body". Tool errors do go to the hub's own log as `Tool '<name>' failed: ...`, without the agent; for the 413 I found no record. **Check that log for 27 Dec.** Fix: audit every refused call.

## Item 9: STANDS WITH CORRECTION (wrong lead cause)
B's file table is right, but does not explain #7712. I replayed it: three `text/x-python` files of 1357, 3113 and 3344 bytes, ChatGPT kind, persona, public endpoint. `get_attachment` **is** in `tools/list` (21 tools, `readOnlyHint: true`) and returns all three as text. So scopes, tool set, annotations, type and size are not the cause.

What the reader sees (real output):
`#1 p text tenure->work att:01MB07...,01MB07...,01MB07... id:01MB07...` then `| three files for you to run`

- `att:` is explained nowhere: not in the server instructions, the legend, any reading tool or `get_attachment`. They do explain `body:N` and `data:`.
- No file name, type or size; only `get_message` shows them, and Malachi did not call it.
- `get_attachment` speaks of "an envelope's `attachments[].id`"; a compact reader never sees an envelope. It then talks of "the hub's disk".
- The only other mention of files is in `send`: "uploaded with POST /v1/rooms/{room}/attachments", a REST path a connector cannot use.

A model can fairly conclude that files live on a REST side it cannot reach. **That this happened is INFERRED**; an untraced bad call is the rival. The missing explanation is PROVEN and meets every compact reader.
Cause of the class: the compact format shortened the line and nobody checked that each marker still leads to a tool. Same class: `send` names `message_status`, which cloud agents lack.

**Ship first** (B has it as point 8, last): `att:run.py(python,1KB)=<id>` plus "get_attachment(id) opens it" in the legend and tool text; drop the REST path and local-disk wording from the reduced set. Test: every header marker is explained and names an offered tool. Then try it in ChatGPT.

## Item 8: hub behaviour STANDS; "most likely cause" NOT PROVABLE HERE
B's rule "only reads = held on the Claude side" is wrong. Three candidates now:
1. **Wrong address (new).** Duet's one failure, 16:52Z, is 10:52 Central, the morning. PROVEN: `404 room not found` comes from `#name` for a group, other capitals, a DM id with the names swapped, or an agent's name used as a room. `send` gives the same 404. A room that exists but is not yours gives 403. A run told "not found" may well not try to post. **The audit row's `target` holds the address it used.**
2. `send` refused without a trace (over 16 KB fits a long test result). The hub log settles it.
3. Held by Claude. Vendor text supports it: a tool on "Always ask" may "wait for your answer or finish without the tool". But Claude's own tasks start in Auto.

What a model sees for `send`: `readOnlyHint: false`, no destructive hint. **`read_inbox` and `wait_for_message` look exactly the same**, so a client that holds writes also stops the run reading its inbox. B's hint fix misses these two, `working_on`, `claim_task` and `update_task`. No vendor page I read says a hint changes unattended approval: cheap, no cure.
Ways to leave a result when the write is held: **none**; the 10 read-only tools store nothing. That is right: never label a writing tool read-only to get past the owner's own setting. B's "expected report" with a deadline is right. Add: a 404 lists the caller's rooms; accept `#name` and a swapped DM id.

## Item 5: root cause 1 STANDS; the 60 s grace REFUTED as designed
**Family-only revocation: sound.** RFC 9700 §4.14.2 speaks of the active refresh token and its grant; Auth0 ends the family. Tried as a patch: v2, v3, v4, v5 and v7 pass and no test in the four OAuth files breaks. Two gaps to close in the same change (PROVEN):
- After an app disconnects with its refresh token, its access token works for up to 1 h more (`revoke_token`).
- Five sign-ins of one app leave five live chains: show and end old ones on the page.

**Grace: B understates the cost.** B says a thief inside the 60 s "is not detected at once". PROVEN: **never.** Both sides hold their own live branch; 50 hourly refreshes on each side, no alert. That gives up the replay detection RFC 9700 requires for public clients, and breaks 6 existing tests.
Same benefit, prototyped: **one heir.** Siblings may be minted for 60 s; once one has been refreshed for over 60 s, using another ends the family and alerts. The thief is found at the second party's next refresh (about an hour), an honest race survives.
Nothing shows yet that Gemini raced (question 3 below).
**Ship first:** family-only, disconnect alert for every ending, record the gap on each replay. Grace only if gaps are short.
v10's loser is a rule pinned today. "Do not press finish move for Duet" STANDS.

## Item 6: STANDS
- (b), the silent line muting the alarm, is real and **pinned on purpose** by `test_the_doorbell_or_ladder_already_told_him`. The test assumes Ayman was told, but the lapse line is class REPORT and never pushes. It needs an agent with `notify=all` in some room; team rooms are set so.
- "Any heartbeat = read" is documented (`duet-doorbell.md`), still wrong.
**Ship first:** `_said_elsewhere` counts only INTERRUPT (few lines, change that test); then cursor or displayed only.

## Item 20: STANDS
I read both rooms whole: no request in #brain-inbox, no indexer line in #brain-updates. Retention cannot have removed any (`hub/console/retention.py` protects both).
Deeper than G says: **nobody has the job of author.** The librarian's instructions forbid changing a note's meaning and let it write only on a request that "carries the content". Debts sent to it would probably be left as open questions (INFERRED). Change that rule first.
The fix is larger than needed: a daily reconcile alone finds missing and old notes. Closing a debt on "a newer note" can be fooled by a tag edit: the note must name the source. **Ship first:** indexer counts and its two alarms by a direct route, and the reconcile as a read-only list.

## Item 21: STANDS; recommendation A needs four corrections
The budget holds on a good day (72 measured); the failure logic of the code to be reused does not (PROVEN at the live 30 s tick):
1. **Late answers burn the budget.** ntfy accepts, the reply is lost, the move is not recorded: 360 messages in 3 h against 250 a day.
2. **Budget gone = false alarm.** After a 429: 240 tries in 2 h without backing off, and his phone says "The Mini has gone quiet" while all is well. Note each attempt before sending (apart from the move), back off, cap the day.
3. **No all-clear.** One line, never "back since".
4. "Rings at once" plus the scheduled push = two alerts for one fault (item 10 again). Send the immediate one under the same id.

Also: a loop must beat only after a *successful* pass; `unread.loop` swallows errors and carries on.

**/healthz 503** (deploy, selftest and status tried with a stub, the rest READ):

| Consumer | Effect |
|---|---|
| Deploy (`launchd_wait_healthy`, 60 s) | fails and **rolls back** on a low disk or a lock that is not the code's fault, so the repair cannot ship. With a start grace it passes and proves nothing |
| `selftest_task` | waits its full time, as if the hub were down |
| `setup-macbook.sh`, `outside_test.py` | FAIL with the wrong reason ("is the Mini awake") |
| launchd, Tailscale Serve and Funnel | none: they never read it; the public side answers 404 |
| `prod.sh status`, console | red, as wanted |

A write test inside the request can wait 5 s on a lock; callers wait 2 s. **Keep `/healthz` as "process answers"** and add `/readyz` that reads the last recorded beats; use it for the push, `heartbeat.sh`, status and console.

## Needed from the Mini
1. Hub log, 27 Dec: `Tool 'get_attachment' failed`, `Tool 'send' failed`, with times.
2. Audit row 27 Dec 16:52:09Z: `target`. And the names of Duet's other 10 calls.
3. 20 Dec: time between the refresh token's `used_at` and `oauth.replay`.
