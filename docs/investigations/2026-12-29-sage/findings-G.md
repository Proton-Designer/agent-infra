# Findings G: items 20 (Brain out of date) and 21 (no off-site alarm)

Code read and run at main 788d60bd, 29 Dec 2026. PROVEN = I ran it or saw the evidence. READ = from code only. INFERRED = my conclusion.
Not seen from here: anything on the Mini itself (prod.env, launchctl, logs, usage database, direct messages to the librarian).

---

## Item 20. The Brain is out of date

### 1. Status now
Open, and worse than the log says. The log states the symptom correctly and one part of the cause wrongly.

| Claim in the log | Result |
|---|---|
| 102 of 117 notes last changed in November | Consistent. I did not count all notes. Drive (metadata only) shows 18 files in Atlas changed since 1 Dec: 11 are Jarvis's own files, 1 is the librarian's state note, 4 are in a library he keeps for himself, 2 are the notes on the hub itself. No other project, business or person note changed. PROVEN |
| Nothing on FlowMetric or Home Base | A Drive full-text search of Atlas for "FlowMetric", and for "Homebase" or "Home Base" in titles, finds nothing. PROVEN (Drive search only; text such as "MyHomeBase" was not ruled out) |
| Nobody asked the librarian after 25 Nov | Too kind. **#brain-inbox has never held a request.** Its whole history is one validation test (#357, 23 Nov 07:05 UTC) and 14 "agent left" lines. PROVEN for the room. Direct messages to the librarian: unknown |

### 2. Which of the four things is broken

| Possible fault | Verdict | Evidence |
|---|---|---|
| Notes not edited | **Yes. This is the fault** | Drive dates above |
| Graph not indexed | No sign of it | The librarian's daily passes list exactly the files Drive shows as changed (for example pass 36, #8021). It reads the graph's change list. PROVEN up to 28 Dec 10:01 UTC |
| Agents do not write or ask | **Yes** | Inbox empty since it was made; no code path writes a request |
| Agents do not read | Nothing makes them read. How often they do is unknown | See "Reading" below. The usage log is on the Mini |

The librarian did not stop. It posted on 24 of the 36 days from 23 Nov to 28 Dec, and from 26 Nov almost always within a minute or so of 10:00 UTC (04:00 Central). It checks what changed in Drive, finds only Jarvis's files, and reports "nothing to fix".

### 3. Root cause

**Trigger.** In late November the first filling of the Brain ended.

**Mechanism, three layers**

1. **No event in the world makes a note request.** Finishing a card, starting a team, changing a goal, ending a venture, a decision by Ayman: none of them writes to the librarian or to #brain-inbox. No file under `hub/` contains `room-brain-inbox` except the migration that creates it. PROVEN (`test_finished_team_work_asks_nobody_for_a_note`, `test_nobody_who_is_told_how_to_work_is_told_about_the_brain`).
2. **The path from the Brain to the librarian is cut as well, on purpose.**
   - The hub wakes the librarian from the indexer's lines "indexer: 3 created ..." in #brain-updates (`hub/delivery/librarian.py`).
   - Commit 972edc5d (23 Nov) and migration 014 took `brain-indexer` out of all system rooms. Its posts get 403.
   - Commit 05444916 (30 Nov) saw this and pinned it with a test, "which would wake the librarian" (`tests/auth/test_services_channels.py:32`).
   - **No such line exists in the room's whole history.** PROVEN. The 4-hour trigger, the "10 changes" trigger and the quota gate can therefore never fire in production. With the gate on, its log would say "no work: no note changed" for ever. PROVEN (`test_with_the_gate_on_it_says_no_work_for_ever`).
   - What does run is a side effect: `scripts/librarian.sh` starts a fresh conversation at 04:00, and the start-up checklist includes a pass. READ, and it fits the times.
   - The guide (`docs/hub-agent-guide.md` 3.10b) still says "reviews every 4 h or after 10 changes".
3. **The pass looks only at notes that changed.** A note that should have changed and did not is invisible to it by design.

**Root cause (the missing rule).** The Brain is maintained by *edits*, not by *truth*. Nothing in the system holds "every live project, person and decision has a note, and that note is not older than the last thing that happened to it". No part is responsible for that rule, so no part can notice that it is broken. The dead trigger in layer 2 makes this worse but is not the cause: repairing it alone would give more passes over the same Jarvis files.

**Why nobody noticed**
- Every signal is green. The passes say "fixed 0, left for review 0", the indexer is healthy, the nightly alarms look at orphans, dead links, number of findings and index size (`brain/nightly.py`).
- No check knows age. An active, volatile project note untouched for two years gives no finding in any of the 8 checks. PROVEN (`test_an_active_project_note_untouched_for_a_month_is_no_finding`). The nearest check, `review_due`, needs a `review_after` field that neither the note template nor the conventions mention.
- A missing project can show only as a dead link, if another note happens to name it.
- The refused post is one warning in a log on the Mini.
- **The same refusal swallows the Brain's own alarms** to #ops: "Google credentials were rejected, indexing is stopped" and "polling is failing". PROVEN (`test_the_brains_own_failure_alerts_are_refused_too`). If Google cut the indexer off, #ops would not hear it. The nightly notice, if switched on, would tell within a day.
- The tests of the trigger insert the indexer's line straight into the database, so they pass although the real path is refused.

**Gaps in the daily passes.** Passes 17 to 20 (6 to 9 Dec) and 26 to 29 (15 to 22 Dec) have no post, and the second gap is 8 days for 4 pass numbers. So there were days with no pass and passes with no report. Nobody was told. Cause unknown (needs the Mini). The numbers are the librarian's own: INFERRED.

### 4. Which hub events should make a note request

| Event | Today | Should |
|---|---|---|
| Team or project created | nothing | yes: project note missing |
| Team archived, project ended | nothing | yes: set the note's status |
| Goal set, changed or closed | nothing | yes, for the project of that goal |
| Card completed | nothing. Case cards (`hub/teams/cards.py`) exist, off, and never go to Drive | no request per card. One per project when 10 cards or 7 days have passed since the note changed |
| Decision by Ayman | nothing | yes |
| Fact: venture live, paused, ended | nothing, also with facts on. PROVEN | yes |
| Fact: home, trip | nothing | no: it belongs to the facts table, not to a note |
| Note edited in Drive | refused post | wake the librarian for tidying |
| Project outside the hub (GitHub repo, claude.ai project, local folder) | nothing can see it | yes, through the list in 7.3 |

### 5. What the new facts part fixes once on
**Fixes:** the few things that go stale fastest and hurt most (which ventures are live, home, current trip), each with a date and a source, and shown to agents on the hub.

**Does not fix**
- It writes no note. `card.note_text` makes the text of an "Ayman now" note and nothing calls it. PROVEN
- It keeps a status of one word (live, paused, ended). What a project is, who is in it, what was decided and why has no place there.
- It knows a venture only when somebody adds it. FlowMetric is missing there for the same reason as in the Brain.
- Cloud agents (tier `public` or `external`: Sage, Duet, ChatGPT, Gemini, Perplexity) get the short card only and may not ask about one subject or its history. PROVEN
- Agents not on the hub get nothing.

### 6. Variants

| Variant | State | Reason |
|---|---|---|
| Note edited from the MacBook, phone, Drive web, another agent's Drive connector | safe | The indexer polls Drive's own change list, whatever device made the change. READ; matches the passes |
| Note edited while the Mini sleeps or restarts | safe | The page token is saved only after the batch is done; the next poll catches up. READ |
| Private notes | by design | never indexed |
| **Documents in claude.ai (artifacts, Claude Docs)** | **affected** | Not in Drive, so the Brain cannot see them. Ayman's plan pages and this issue log live there |
| Claude Code team lead or engineer | affected | The charter every member gets does not mention the Brain or the librarian. PROVEN. The index at session start needs `BRAIN_INDEX_NOTE=1`, off by default |
| Other Claude Code sessions (Mini, MacBook, new machine) | affected | same; the text telling agents to write notes is `templates/agent-preamble.md`, to be pasted by hand |
| claude.ai, Duet, ChatGPT, Gemini, Perplexity | affected | Can post in #brain-inbox, but only on their own idea. Reading needs a second connector (`/brain/mcp`). Sage has the scopes and no Brain tool in its hub connector. PROVEN for Sage; the others unknown |
| Voice (Jarvis) | affected in reverse | The only regular writer. It writes about itself, inside its own folder |
| Scheduled runs, sdk workers | affected | no instruction, no hook |
| Librarian: rate limited, second account, expired sign-in | affected | A missed pass is told to nobody. With no message sent to it there is nothing unread, so the new unread alarm stays silent too |
| Second Claude plan or account for the librarian | unknown | It writes new notes through that account's own Drive connector; another account may have none |
| Projects created outside the hub | affected | no list of them exists |

**Effects.** Agents answer from their vendor's old memory. Two agents give two answers. New agents start with a November picture. Ayman repeats himself. "Not in the Brain" reads as "does not exist".

### 7. Proposed fix: one mechanism, "note debts"

1. **A table `note_debts`** in the hub: subject, reason (`missing`, `behind`, `changed`), source id, opened, asked, tries, note id, closed. One open row per subject. The events of section 4 add rows in the same transaction as the event, so none is lost. This replaces the chat room as the transport. #brain-inbox stays for free-text requests, and a post there opens a debt too.
2. **A daily reconcile** that needs no event, so a forgotten hook cannot reopen the hole. For every live subject: is there a note (title or alias)? Is it older than the subject's newest activity by more than 7 days? If so, open a debt. This is the missing rule, checked.
3. **The list of live subjects** = active teams, active goals, ventures and projects in facts, repos in `HUB_PIPELINE_REPOS`, and a short list Ayman edits on the Board page for everything outside the hub. Outside agents get one tool, `suggest_note(subject, why)`, pointers only.
4. **The librarian** gets one message a day with the open debts, through the quota gate; the gate counts debts as work. Its instructions gain: "gather from the hub what happened, write or update, and say what you could not find". It drafts only from sources it can cite.
5. **Closing is checked by the hub, not claimed.** A debt closes when the indexer reports a note for that subject newer than the debt.
6. **Overdue** (3 days) goes into Ayman's digest: "2 projects have no current note: A, B". That also exposes a librarian that is dead, rate limited or signed out.
7. **Indexer to hub:** post counts to `POST /v1/brain/changes`, checked by identity like `/v1/brain/notices`, writing `librarian_state` directly. No room membership. Add the two alarms (`auth_expired`, `polling_failed`) as notice kinds. Remove the pinned refusal test; test the real path end to end.
8. **Reading:** two lines in the team charter and in the hub connector's instructions (search the Brain before answering about a project; open a debt when it is missing or wrong), and `BRAIN_INDEX_NOTE=1`. For cloud agents, add `search_notes`/`read_note` to the hub connector, with the scopes they already hold.

Files: `hub/brain/debts.py` (new) with a migration, `hub/delivery/librarian.py`, `librarian_gate.py`, `brain_notices.py`, `brain/events.py`, `brain/alerts.py`, `hub/teams/provision.py` and `pipeline.py`, `hub/goals/service.py`, `hub/facts/service.py`, `hub_teams/charter.py`, `integrations/librarian/CLAUDE.md`, `docs/hub-agent-guide.md`. Off, shadow, on, like the other parts. Shadow first: the list of debts alone is already worth reading.

**Rejected:** "tell agents to post in #brain-inbox". That rule has been in the guide since November, with zero posts.

**Tests:** each event opens exactly one debt; reconcile finds a subject with every hook removed; a claimed but unwritten note stays open; librarian revoked, so the digest names it; the indexer's real class against the real hub; gate runs on debts alone; a cloud agent can suggest but not close.

**Ayman's own step:** name the projects outside the hub once, and say which of them should have notes. That library stays on hold until he says otherwise.

### 8. Trying to disprove it
- *"The librarian was down."* No: it posted on most days.
- *"The indexer is broken."* No: its change list matches Drive.
- *"Repairing the trigger is enough."* No: with the refusal lifted the trigger works (PROVEN), but it fires only on edits.
- *"Facts solve it."* Only for a few one-word values.
- Still open: direct messages to the librarian. Pass 30 (23 Dec 05:36 UTC) ran off schedule and fixed things, so somebody probably asked it directly at least once. That would change "nobody ever asked" to "hardly ever", not the cause.

---

## Item 21. No off-site alarm if the hub goes down

### 1. Status now
Open. The local half has been built since 26 Nov (48b3e3d3) and the hub identity `heartbeat` exists since 28 Nov. PROVEN. It does nothing until a URL is set, and the log still says none was chosen. Whether the job is loaded and what prod.env holds: needs the Mini.

**What `scripts/heartbeat.sh` does (every 60 s, launchd, on the Mini)**
1. If neither `HUB_HEARTBEAT_URL` nor `HUB_HEARTBEAT_NTFY` is set: exits 0 and looks at nothing, even with the hub dead. PROVEN
2. Otherwise asks the hub for its inbox counts with a real token, then brain-mcp's `/healthz`.
3. Both well: calls `HUB_HEARTBEAT_URL`. An outside service rings when the calls stop.
4. Three failures in a row: one line to `HUB_HEARTBEAT_NTFY`, once per outage.

So the switch waiting for a URL is there, for Healthchecks.io. The ntfy half alone cannot tell of a dead Mini or a dead network: it runs there.

### 2. What tells Ayman today
"Same machine" = the watcher is on the thing it watches.

| Failure | Told today by | Same machine? | Told? |
|---|---|---|---|
| Hub process dead | launchd restarts it; nothing speaks if that fails | yes | **no** |
| Mini off, asleep, no power | the hub's own "machine silent" alarm runs on the Mini | yes | **no** |
| Home internet down | nothing can leave | yes | **no** |
| MacBook silent | hub, after 60 min | no | yes |
| Tailscale process dead on the Mini | supervisor report to hub, after 5 min | yes, but pushes still leave | yes |
| Tailscale signed out | nothing found. READ | yes | **no** |
| Funnel off (cloud agents cut off) | nobody: the check passes when *nothing* is published. PROVEN: exit 0, and exit 3 only with `--require`, which the hub's watch and the daily self-test do not use | yes | **no** |
| ntfy.sh down | the notices wait; nothing else carries them | no | **no** |
| Disk filling | supervisor message at under 20 GiB | yes | yes, while the hub can still write |
| Disk full | nothing sure: the hub cannot store its own alarm. INFERRED | yes | **no** |
| Hub up, background loops dead | nobody. Ending all 15 loops leaves `/healthz` at 200. PROVEN. No loop is watched | yes | **no** |
| Database locked by another process | `/healthz` stays 200; the heartbeat's request does fail (its token's last-use time is a write). PROVEN | yes | **no** (heartbeat off) |
| Heartbeat job dead | only an outside service would see it | yes | **no** |
| brain-mcp or indexer dead | supervisor report to hub, after 5 min | yes | yes |

The daily self-test line in #ops would be missing, but nobody watches for a missing line.

### 3. Root cause
**Every watcher runs on the machine, network and process it watches, and speaks through the hub.** An alarm of that kind can only report failures it survives. What is missing is the rule "silence is an alarm": something *outside* must hold a message that is delivered unless the hub keeps withdrawing it.

Two reasons it stayed open since November:
- The design made the outside half depend on Ayman opening an account, and "not set up" was made silent and exit 0. So nothing ever showed that the alarm was off.
- `/healthz` is the constant `{"status": "ok"}` (`hub/app.py:412`). Even with an outside service, "answers" does not mean "works".

### 4. The Board's quiet push
`hub/items/sender.py:680`. It leaves "The Mini has gone quiet. Reminders may be out of date." at ntfy for 45 min ahead and moves it every 20 min. If the hub stops, it arrives 25 to 45 min later. PROVEN.

- **Runs only when** the sender is `on` **and** a collector is on **and** Ayman has an ntfy wake. In `off` and `shadow`, or with no collector, a dead Mini says nothing. PROVEN. The Google sign-ins are still to come, so **it covers nothing today**, and still nothing after facts and owners go on.
- **It mixes two questions.** When one Google sign-in ends while hub and Mini are fine, he is told "The Mini has gone quiet". PROVEN (`test_a_google_sign_in_that_ends_...`). He also gets "No news from mail". This should be fixed before the collectors go on: a false alarm teaches him to ignore the real one.
- It proves only that the collectors' loop runs. The doorbell loop could be dead.

**Can the same push cover the whole hub with no new account? Yes.** The send, move and withdraw code (`NtfyPush`) is there and uses the topic his phone already has. ntfy documents this very use as a dead man's switch (10 s to 3 days ahead).

**Message budget.** ntfy.sh allows 250 messages a day. Every move is one message.

| Move every | Set ahead | He hears after | Messages a day |
|---|---|---|---|
| 20 min | 45 min | 25 to 45 min | 72 |
| **15 min** | **35 min** | **20 to 35 min** | **96** |
| 10 min | 25 min | 15 to 25 min | 144 |
| 5 min | 15 min | 10 to 15 min | 288, over the limit |

Alerts were 113 in about 12 days, so 96 a day leaves room. There must be **one** such push for hub and Board, not two (72 + 96 = 168 would still fit, but is waste and rings twice). The limit is counted per sender address, so anything else at home that posts to ntfy.sh shares it.

### 5. Options outside

| Option | Free limits | New account? | Sees | Cannot see |
|---|---|---|---|---|
| **A. ntfy dead-man push from the hub** | 250 messages a day | **no** | hub, Mini, power, home internet; loops, disk and locks if the hub only moves it when those are well | ntfy.sh itself down; Funnel broken; phone off |
| **B. GitHub Actions, scheduled, in the hub's own repo** | 2,000 min a month; at most every 5 min; runs may be delayed or dropped | **no**, the repo exists | the public address from outside: Funnel, DNS, certificate, hub. Alarm by e-mail, a second channel | anything inside the hub; not punctual |
| C. Healthchecks.io | 20 checks, 100 log lines each | yes | the same as A within minutes. The code (`heartbeat.sh`) is ready; works with ntfy | Funnel; what the local check does not ask |
| D. UptimeRobot | 50 monitors, every 5 min. Heartbeat monitors not in the free plan; 5 integrations, ntfy not among them | yes | the public address, like B, more punctual | inside of the hub |
| E. Cloudflare Worker | 100,000 requests a day, 5 cron triggers | yes, plus code to look after | either way | nothing special; most work |
| F. Google Apps Script | 90 min trigger time a day, 20,000 fetches a day, 100 mail recipients a day | no new one, but a new permission on his Google account | the public address; can mail him | inside of the hub; one more thing to look after |

Sources: [ntfy publish](https://docs.ntfy.sh/publish) (delays, dead man's switch; limits table not readable there), [ntfy limits, v2.6.2 docs](https://github.com/binwiederhier/ntfy/blob/v2.6.2/docs/publish.md) ("On ntfy.sh, the daily message limit is 250"; an old copy), [ntfy integrations](https://docs.ntfy.sh/integrations/), [Healthchecks.io pricing](https://healthchecks.io/pricing), [UptimeRobot pricing](https://uptimerobot.com/pricing.md), [Cloudflare Workers limits](https://developers.cloudflare.com/workers/platform/limits/index.md), [GitHub schedule](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows), [GitHub included minutes](https://docs.github.com/en/billing/reference/product-usage-included), [GitHub run notifications](https://docs.github.com/en/actions/concepts/workflows-and-actions/notifications-for-workflow-runs), [Apps Script quotas](https://developers.google.com/apps-script/guides/services/quotas.md).

### 6. Recommendation: A
No account, no new topic, code only, and it closes the largest holes at once: hub, Mini, power, internet.

**Build**
1. `hub/alive.py`: every background loop reports a beat with its own longest allowed silence. A loop started without one fails a test. Healthy = all beats fresh, one real write to the database succeeds, disk above a floor.
2. `hub/delivery/deadman.py`: an own loop, always on, not part of the Board. Healthy: moves the one push (15/35 min). Not healthy but alive: stops moving it and rings at once, naming the part ("the hub runs but its doorbells have stopped").
3. Take the quiet push out of `hub/items/sender.py`; a dead collector keeps its own "No news from mail" only. Text: "The hub has gone quiet (since about 14:20). The Mini, its internet or the hub is down."
4. `/healthz` answers 503 when not healthy, with a short grace after start so deploys do not roll back.
5. "Pause the alarm for N hours" for planned work (up to 3 days, ntfy's own limit), told on the page with its end.
6. No silent "off": if there is no ntfy wake, or a move failed for over an hour, the page and Home say "no off-site alarm". `heartbeat.sh` without a URL says "off" in its log and in `prod.sh status`.
7. The hub's Funnel watch and the daily self-test use `--require` when the public endpoint is enabled.

**Second step, also without an account: B**, every 30 min (about 1,440 of the 2,000 minutes a month if each run counts as one full minute; that rounding is INFERRED, and other workflows in that account share the total). It asks for the public page `/.well-known/oauth-protected-resource`, which needs no token, and fails the run after three tries. It covers what A cannot: Funnel, and ntfy.sh being down.

**C stays optional**, for minutes instead of half an hour.

**Tests:** hub killed, Mini off, network cut: one push, 20 to 35 min; each loop ended: named at once; disk full; locked database; Google signed out: no such push; sender off, shadow and on; restart and deploy under 20 min: silent; ntfy down for a while: catches up; planned pause; messages a day at most 100; two hubs (staging) never share an id.

**Ayman's steps**
- A: none to build it. He says yes to "may ring at night" (my suggestion: yes, a dead hub is a real outage), and once tries it with the Mini's network off for 40 min.
- B: a yes to the scheduled run in the repo; e-mail for failed runs switched on in his GitHub settings.
- C: only if he wants it: open the account, put the URL in prod.env, load the job.

### 7. Variants

| Variant | With A | With B |
|---|---|---|
| Hub dead, Mini off, power cut, home internet down | covered | covered if Funnel was on |
| Loops dead, disk full, locked database | covered by the health rule | no, unless `/healthz` is made public |
| Funnel off, certificate or DNS broken: Duet, ChatGPT, Gemini, Sage cut off | no | covered |
| Tailscale signed out (console unreachable) | only if added to the health rule | covered in effect, Funnel goes with it |
| ntfy.sh down | no | covered (e-mail) |
| Mini asleep for hours | rings, correctly: the hub is away | covered |
| Short restart or deploy | silent | may fail one run; three tries over 5 min |
| MacBook off | not affected | not affected |
| Hub moved to a new machine | goes along; the old one must be off or have its own id | same address |
| Any agent type or Claude plan | not affected: no agent is part of it | same |
| Phone off or without network | arrives later | in his mail |

**Effects while open.** Every agent's messages stop, doorbells stop, and the hub's own alarms stop with them, so silence looks like a quiet day. Ayman finds out by using it.

### 8. Trying to disprove it
- *"launchd restarts the hub."* Only a crash on a running Mini. Not a hang, a dead loop, sleep, power or network.
- *"The new unread alarm covers it."* It is a loop inside the hub.
- *"The heartbeat covers it."* Without a URL it does nothing (PROVEN). I first expected it to miss a locked database; it does not.
- *"The quiet push covers it."* Only with the collectors on.

---

## Reproduction
Worktree /home/user/inv-G, uncommitted. The first five files describe the defect, so they pass; `_wanted` says what must hold after the fix, so it fails.

```
uv run pytest -q tests/delivery/test_repro_G_librarian_path.py   5 passed
uv run pytest -q tests/facts/test_repro_G_brain_gap.py           5 passed
uv run pytest -q tests/items/test_repro_G_quiet_push.py          6 passed
uv run pytest -q tests/scripts/test_repro_G_heartbeat.py         3 passed
uv run pytest -q tests/delivery/test_repro_G_alive.py            3 passed
uv run pytest -q tests/delivery/test_repro_G_wanted.py           3 failed (as intended)
all six together                                                 3 failed, 22 passed
```
Funnel check with nothing published: `tailscale_expose_check.py check` exits 0; with `--require` exits 3.
Existing tests around it (librarian, gate, services, heartbeat, attention): 54 passed.

**Not reproducible here:** a real disk full, launchd, sleep, a real ntfy delivery, the live Funnel, what prod.env holds.

## Causes shared with other items
1. **Silence is never an alarm.** 1, 5, 6, 8, 18, 20, 21: something stopped, and the lack of a signal was read as "all is well". One table of "what should be heard from, and how often", with an outside watcher for the hub itself, would serve them all.
2. **A post refused with 403 is only a line in the sender's log.** It hid the Brain's alarms here. Worth checking for item 8.
3. **Off and broken look the same.** Heartbeat without a URL, gate "no work", Funnel check with nothing published, a nightly that is not switched on.
4. **Tests that write the row by hand** instead of going through the real sender passed over a cut path.
5. **Nobody reconciles against the world.** Notes (20) and cards (19) are both kept by events and habits, with nothing that compares them with what is true.

## Needed from the Mini (read only)
1. Is `HUB_HEARTBEAT_URL` or `HUB_HEARTBEAT_NTFY` set in prod.env (yes or no, not the value)? `launchctl list | grep heartbeat`, and the last lines of heartbeat.log.
2. `HUB_LIBRARIAN_GATE`, `BRAIN_NIGHTLY`, `BRAIN_DETECTORS`, `BRAIN_INDEX_NOTE`, `BRAIN_PROPOSALS`: on or off.
3. `SELECT date(created_at), sender_id, COUNT(*) FROM messages WHERE room_id LIKE 'dm:%librarian%' GROUP BY 1,2`
4. `SELECT * FROM librarian_state`, the last 10 lines of librarian-gate.json, and "hub event refused: 403" in brain-indexer.err.log.
5. `brain doctor`: calls to the Brain per agent and day since 1 Dec (who reads it).
6. librarian.log for 6 to 9 and 15 to 22 Dec.
7. Is his ntfy wake on ntfy.sh, and what else at home posts there?
8. Is the Mini set never to sleep, and to start again after a power cut?
