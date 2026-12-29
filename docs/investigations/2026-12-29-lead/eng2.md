# ISSUE-INVESTIGATION, eng2 half (identity, connectors, console, pipeline, tests)

Investigation only: no code changed, live hub read only. Code at main `f02c5ce3`, deployed `d0e7a699` (2026-12-29 ~07:00 UTC).
Probes (throwaway tests, run in a worktree): `probe_eng2_attachment.py` (attachment, voice, persona), `probe_eng2_unread_shadow.py`.
Words used: **reproduced** = shown by a test or a pure-function run; **traced** = code plus live rows; **unverified** = not proven.

---

## 1. Any chat on a shared connector can pass as a persona
1. **Status:** open. `PERSONA-PIN` is backlog only.
2. **Root cause (reproduced):** a persona is selected by a name in the tool arguments, and authority is the connector's one token
   (`hub/mcp/keyed.py:32-55`, `hub/agents/personas.py:205-233`). Nothing about the calling chat is checked or even recorded. The module
   says so itself (`personas.py:11`: "not a wall"), so this is the design, not a bug in it. The hub is `stateless_http=True`
   (`hub/mcp/hub.py:159`) and `initialize` returns **no `Mcp-Session-Id`**.
3. **Reproduction:** two separate MCP sessions on one public `gemini` token, both passing `persona:"alfred"`: both act as `alfred` (parent
   `door`). Live: all 31 Alfred calls are audited as `{"via":"oauth-client-b1b1"}` only; a new chat's calls look the same.
4. **Variants:** every connector door (claude.ai, ChatGPT, Gemini, Perplexity) on the public endpoint, any machine or network. Personas now:
   `alfred`, `malachi`, `duet-persona`, `sage`. The door id itself is equally usable by any chat. Not affected: Claude Code and other
   local/static-token agents (one token each), voice.
5. **Effects:** a new or other chat can read the persona's inbox (and mark it read), send as it, report on its tasks. Audit cannot say which chat.
6. **Root fix:** identity per chat needs something per chat. Options, in order: (a) one connector/slot per identity that matters (real
   separation, costs Ayman setup); (b) pin a persona to a vendor conversation id **if** a vendor sends one (request `_meta` / headers:
   unverified, needs a measurement); (c) accept and label. **Warning:** PERSONA-PIN phase 1 as written hashes `Mcp-Session-Id`, which a
   stateless server never issues, so it would record nothing. Phase 1 must instead record which headers and `_meta` keys (names and a hash
   of values, never tokens) each vendor sends. Test: two sessions naming a pinned persona, the second is refused.
7. **Files:** `hub/mcp/keyed.py`, `hub/mcp/hub.py`, `hub/agents/personas.py`, `hub/public/app.py`, a migration, the persona console panel.

## 2. Alfred disconnected for a week, and "still not calling"
1. **Status:** disconnect fixed (`ad990eb3`, deployed). "Still not calling" is **out of date**: Alfred called 28 Dec 16:24, 17:04, 21:14
   and 29 Dec 05:23 (`audit_log`). New finding: its 27 Dec DMs from lead (#7362, #7390) are still unread and no alert will come (see 2b).
2. **Root cause (traced):** `oauth.replay` on `oauth-client-b1b1` 20 Dec 01:53 (also 4 Dec 02:22) revoked the whole chain
   (`hub/oauth/service.py:655-695`); no alert then; reconnected only 27 Dec 05:15. The trigger being a lost rotation response is the
   fix's premise and is **unverified** for those two events.
3. **Reproduction:** `tests/public/test_oauth_lost_response.py` (see the run at the end).
4. **Variants:** every OAuth client (claude.ai, ChatGPT, Gemini, Perplexity, slots); static tokens not affected. The fix covers only "the
   successor was never used". A client that keeps two copies (web and phone) and replays the older one after the newer was used still loses
   the connection, by design; now with an owner alert. Claude plan/account: no effect. MacBook/Mini: no effect.
5. **Effects:** a connector silently gone; DMs pile up. A Gemini chat also cannot be woken: Alfred's wake is an e-mail to the owner, so it
   calls only when someone asks it to.
6. **Root fix:** kept. Add: show "connector disconnected" on the agent card until reconnected. The disconnect root (vendor losing the
   response) cannot be fixed here.
7. **Files:** `hub/oauth/service.py`, `hub/console/agents.py`.

## 2b. Found on the way: an outage first seen in shadow mode never alerts (overlaps eng1's "nobody notices")
1. **Status:** open, live now for `alfred` and `team-provisioner`.
2. **Root cause (reproduced + traced):** `hub/delivery/unread.py:288-303`: a new outage is stored with `alerted = mode == "on" and not said`;
   later sweeps take `if state: ...; continue` and never alert. Mode was `shadow` 28 Dec 04:59-05:55 UTC (run log), then `on`. Both
   stored outages have `alerted:false`.
3. **Reproduction:** `probe_eng2_unread_shadow.py`: unread DM, sweep in shadow, three sweeps in on: no alert, state `alerted:False`.
4. **Variants:** any shadow or off-then-on switch; all agent types and machines. Also an outage stored silent because "the doorbell already
   told him" stays silent by design. `LOOKBACK_S` 24 h does not release it: the state stays while the message is unread.
5. **Effects:** the safety net is blind to exactly the agents that were already not reading when it was switched on. The issue log expects
   the provisioner to be the first real alert; it will not be.
6. **Root fix:** store why it was not alerted; when mode is `on` and the reason was shadow, alert once. Test: the probe.
7. **Files:** `hub/delivery/unread.py`, `tests/delivery/test_unread_alarm.py`.

## 3. Malachi "cannot download attachments" (#7712)
1. **Status:** open. **No hub-side failure found.**
2. **What is verified:** `get_attachment` is in the reduced tool set; Malachi has **zero** `mcp.get_attachment` rows ever; the three files
   (#7708, `.py`, 1-3 KB) were in a room it is a member of. **Cause unverified.** Candidates: (a) ChatGPT's stored tool list lacks it
   (less likely: its calls carry `persona`, added 28 Nov, after the tool, 24 Nov); (b) the model never tried it; (c) it needs a file on
   disk with an exact SHA-256, and an MCP result only puts text into the model's context.
3. **Reproduction:** public `chatgpt` agent in a room: the envelope lists id, name, mime, size; `get_attachment` returns the content. Works.
4. **Variants:** for public/external agents there is no `path`; text ≤100 KB inline; other files base64 ≤256 KB, else 413
   (`hub/mcp/tools.py:821-841`). So binaries (the 28 Dec `.tar.gz`) reach no cloud agent in a usable form. Local agents get a path.
   duet-persona (claude.ai) has called it 10 times successfully.
5. **Effects:** cross-agent file hand-off to cloud agents falls back to Mac paths they cannot read.
6. **Root fix:** first measure: ask Malachi to call `get_attachment` on one id and paste the error or result (lead's call; touches nothing).
   Then: if the tool is missing, refresh the connector; if (c), offer a short-lived download URL for cloud agents (security review), and say
   in the send reply when a recipient cannot use a file type. Test: binary attachment to a public agent gives a usable answer.
7. **Files:** `hub/mcp/tools.py`, `hub/messages/attachments.py`.

## 4. Jarvis not answering, and slow
1. **Status:** forwarding fixed (`65e3f05c`, deployed; `jarvis-mini.inbox_to=jarvis-orch`). Slow: fix committed (`~/dev/jarvis` v2
   `b5bc8a3`), hook rendered into the live settings 28 Dec 13:07, **but the orchestrator's claude process has run since 22 Dec**: whether
   it loaded the new hook and CLAUDE.md lines is **unverified**. `~/Jarvis/state/automation-ok` is absent: Contacts/Messages Automation is
   still not approved (needs Ayman).
2. **Root cause:** (a) a send-only voice identity had an ordinary address (traced); (b) `osascript` to Contacts waiting on an unanswered
   macOS approval until the Apple event timed out (from the commit; not reproduced).
3. **Reproduction:** (a) `tests/messages/test_send_only_forward.py`. (b) not reproduced on purpose (would hang/prompt on the live Mac).
   Guard probed as a pure function: it **lets through** `osascript -l JavaScript` with `Application("Contacts")`, `bash -c "osascript …"`,
   `xargs osascript`, `if osascript …`, a script file, and python `subprocess`.
4. **Variants:** (a) only addresses someone configured: a new voice/send-only identity gets no `inbox_to` or `send_only` by default.
   Three `imessage-gtm-tracker` agents also hold unread DMs since November with no sends (stale team, not a send-only case).
   (b) any Automation-gated app (Calendar, Reminders, Mail, Notes, System Events) and any agent on either Mac, not just Jarvis: the hook
   is Jarvis-orchestrator only and names two apps.
5. **Effects:** messages vanish; an agent turn hangs up to 2 minutes and looks dead.
6. **Root fix:** (a) voice kind defaults to `send_only` unless an `inbox_to` is given (test at agent creation). (b) a time limit on every
   `osascript` enforced below the text match (a wrapper on PATH), not a regex on the command; restart the orchestrator and check one refusal.
7. **Files:** `hub/agents/service.py`, `hub/messages/forward.py`; `~/dev/jarvis/l6_orchestrator/hooks/`, `home/settings.json.tmpl`.

## 5. Voice agent on the public endpoint gets the whole reduced tool set
1. **Status:** open (backlog `VOICE-PUBLIC-TOOLS.md`). Latent: the only voice agent (`jarvis-mini`) is local.
2. **Root cause (reproduced):** `McpHub.public_app` picks by `kind == gemini` else reduced (`hub/mcp/hub.py:190-195`); the voice branch
   exists only in `__call__` (`:181`). Two routers, one rule each.
3. **Reproduction:** `public_app(voice, public)` returns the reduced app: 21 tools instead of 3. `voice` is an allowed OAuth client kind
   (`hub/oauth/service.py:47`).
4. **Variants:** any voice identity reaching the public endpoint (OAuth or static public token). Tailnet `/mcp` is correct. The same split
   could miss any future kind with its own tool set.
5. **Effects:** a voice token can call tools it was meant never to have (still within its scopes).
6. **Root fix:** one function chooses the app for both endpoints. Test: table of (kind, tier, endpoint) -> tool names.
7. **Files:** `hub/mcp/hub.py`, `tests/mcp/`.

## 6. Console: live stream, time zone, rules picker
1. **Status:** all three fixed and deployed (`174fd6f7`, `5f82636c`, `10b7e83f` + `52e3ecaa`).
2. **Root causes (from the fixes):** an `EventSource` that gets a non-200 (502 during restart) closes for good; times were formatted in the
   viewer's or UTC zone by several formatters; picker clipped by its card / Enter re-picked the first option.
3. **Reproduction:** their tests (`test_live_reconnect*.py`, `test_time12.py`, `test_rules_picker.py`).
4. **Not gone for every variant:**
   - `/dashboard/classic` (`hub/dashboard/router.py:229`, `static/dashboard.js:19`) still opens a raw `EventSource`: dies on restart.
   - `hub/console/teams_db.py:494` cuts history stamps to the **UTC date** before `d12`: an evening (CT) event shows the next day.
   - `hub/console/brain_health.py:119` prints a UTC time (labelled "UTC", against the Central rule); several `title=` tooltips show raw UTC.
   - `static/channels.js` also has a raw stream; I found no template that loads it (dead file).
5. **Effects:** minor: a frozen old page, a wrong day in directive history.
6. **Root fix:** remove `/dashboard/classic` or give it `live.js`; a test that fails on `new EventSource` outside `live.js`/`nav.js` and on
   date slicing of stamps in `hub/console`.
7. **Files:** `hub/dashboard/`, `hub/console/teams_db.py`, `brain_health.py`.

## 7. Task pipeline
1. **Status:** open, all parts.
2. **Root causes (traced):**
   - `move_task` handles a fixed list of pairs, everything else raises (`hub/teams/pipeline.py:494-543`); there is **no way back to
     backlog at all** (`STATE_OF` submitted has no incoming transition, `hub/delivery/tasks.py:27-35`), no blocked -> complete/review.
   - One assignee per card, and the assignee can never give its verdict (`hub/teams/reviews.py:39,122`): by design. It collides with the
     habit of making the review a card assigned to the reviewer, or splitting one card between two engineers.
   - Blocked cards: nothing ever re-checks them; `hub/teams/forgotten.py:44,74,102` excludes blocked cards on purpose.
   - Completed cards: nothing removes or archives them; the console only draws the newest few (`hub/console/loose.py:200`).
3. **Reproduction:** live `audit_log`, refused `mcp.move_task`: backlog->review 13, not allowed to move 7, complete->in_progress 6,
   blocked->complete 6, backlog->complete 6, in_progress->backlog 3, complete->review 3, blocked->review 2, blocked->backlog 2 (+5 not
   found, 1 old internal error). Today: 693 completed cards (550 older than 7 days); `input_required` cards back to 24 Nov.
4. **Variants:** every team, host and agent type; MCP, REST and `hub-card` share the same function.
5. **Effects:** boards that are not true, wasted turns, verdicts sent by DM instead of recorded, Ayman sees month-old "blocked on you".
6. **Root fix:** one written transition table for the five stages including "park" (-> backlog) and "drop/complete from blocked" with a
   reason; `backlog -> review` when the assignee hands in; a second-reviewer field instead of review cards; a weekly blocked-card review
   sent to the lead; auto-archive completed after 7 days. Tests: every (from, to, role) pair.
7. **Files:** `hub/teams/pipeline.py`, `hub/delivery/tasks.py`, `hub/teams/reviews.py`, `forgotten.py`, `sweep.py`, `hub/console/loose.py`.

## 8. Full checks fail under load
1. **Status:** open. One cause fixed today (`910118d9`: import-time clock in the weekly selftest).
2. **Root causes:** (traced) none of the 24 browser test files is marked `serial`, so real browsers run inside the `-n 5` phase
   (`Makefile:9-10`); several wait fixed times (`test_home_layout_a` 15, `soft_nav` 9, `rules_picker` 8, `chat_follow` 6 sleeps/pumps).
   The Mini is short of memory: 16 GB, swap 9.2 of 10 GB used, Colima 2 GiB / 2 CPU shared with Tenure; `agent-job` holds heavy jobs at
   memory pressure >= warn (hours of queue). (unverified) which of these causes each individual flake.
3. **Reproduction:** selftest: import clock aged 12 min -> 1 failed (before the fix). The others: observed failing in full runs and passing
   alone today; I did not force load (shared Mini).
4. **Variants:** Mini only for the queue; the fixed waits fail on any slow machine, including a cloud runner.
5. **Effects:** red checks get waved through, manual deploys, engineers wait.
6. **Root fix:** mark browser tests `serial` (or a small own pool) as the immediate step; replace fixed waits with "wait until condition";
   inject clocks; run the browser tier somewhere with memory (Duet/CI) if the Mini stays short. Regression test: a lint that fails on a
   `find_browser` test without the marker.
7. **Files:** `tests/console/`, `Makefile`, `pyproject.toml`.

## 9. Remote Control slow to turn on
1. **Status:** fixed for the case seen (`self-slash.sh`); launch flag shipped (`833c368a`). **No running process has `--remote-control`**,
   so the flag takes effect only at the lead's next relaunch: not verified live.
2. **Root cause (lead's account, #8084):** a 5 s command was wrapped in a wait-until-idle helper whose idle pattern a non-breaking space
   broke, while messages kept the lead busy (15:09 to 15:18).
3. **Reproduction:** not attempted (would type into a live pane).
4. **Variants:** `compact-agent.sh` still waits for an idle pane (up to 30 min) with a screen-text pattern: same class. Screen-scraping
   idle checks break on any Claude Code UI change. `self-slash.sh` refuses when the input line has letters; a dimmed placeholder
   suggestion would also count (unverified). Cloud agents not affected (no tmux).
5. **Effects:** Ayman waits; helper text can merge into a command.
6. **Root fix:** kept: send at once and verify; prefer launch flags over typing. Test `self-slash.sh` against saved pane captures.
7. **Files:** `~/.claude/skills/overnight-session/scripts/`, `hub_teams/launcher.py`.

---

## Summary
- Reproduced now: 1 (persona), 2b (silent outage), 5 (voice), 4b guard gaps, 8 (selftest part). Fixed items rechecked by their tests below.
- Traced, not freshly reproduced: 2, 6, 7. Unverified cause: 3 (Malachi), 9 (live flag).
- Biggest risk: item 1 (any chat on a connector can act as Alfred, Sage, Duet or Malachi), and its planned measurement would record nothing.
  Next: 2b, the unread alarm is silent for the two agents that were already not reading.

## Regression tests run for items marked fixed

`tests/public/test_oauth_lost_response.py`, `tests/messages/test_send_only_forward.py`, `tests/console/test_time12.py`, `test_live_reconnect.py`, `test_live_reconnect_team.py` at `f02c5ce3`: 31 passed, 9 warnings in 69.28s (0:01:09)
