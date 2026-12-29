# Findings B: items 5, 6, 8, 9 (and personas passing as each other)

Investigator B, 29 Dec 2026, on main `788d60bd`. Nothing in production code changed; no commit, no hub write.
Marks: **PROVEN** = I ran it, or saw the evidence. **READ** = from code or vendor docs only. **INFERRED** = reasoning.

## Summary

| Item | Log says | What I found | Root cause |
|---|---|---|---|
| 5 Gemini cut off | fixed | One path is fixed (a lost answer, retried in sequence). 10 other tests fail, 9 of them ways to lose a connection silently or for the wrong reason | A sign-in chain has no boundary of its own: one doubtful token ends **every** sign-in of the agent. And the hub only speaks up about one of the ways a connection can end |
| 6 Duet deaf 3 days | fixed (receiver replaced, alarm added) | The class is open. The new alarm can be muted by the old silent one. `routine`, `ntfy`, `slack`, `sms` rings have no follow-up at all | "The transport took it" is recorded as success. No ring has a delivery state that only the receiver can complete |
| 8 Scheduled check could not post | open | Hub side works for a run that is signed in and names its persona. Most likely stopped on the Claude side, before the hub. Exact cause needs the run's transcript or the Mini's audit log | Nobody owns "a run was due and its result did not arrive": a scheduled run is not an identity, has no expected result, and a refused or never-made call leaves no trace |
| 9 Files on ChatGPT | open | Small plain text works. In my 16-file sample 11 are unreadable for a chat model on **every** cloud connector, not only ChatGPT | Files are typed by the sender's file extension and sent as base64 text. The sender is never told the reader cannot open them. There is no paging, no image or text-extract path and no public download |

**One shared cause:** the hub treats an *accepted hand-over* as a *finished delivery*. A grant row = "connected" (5), HTTP 201 = "rung" (6), "the run is scheduled" = "it reported" (8), upload 201 = "they have the file" (9). Each lacks the same thing: a state that only evidence from the receiving end can close, with a deadline and an owner alert. The daily checks skip cloud agents on purpose (`scripts/dod_check.py` `is_connector` -> always INFO; `scripts/selftest_weekly.py` "Never: connectors, voice, Spectre ..."), so exactly the agents that broke are never tested.

---

## Item 5. Alfred (Gemini) cut off by a reused refresh token

### Status
The shipped fix (`791ffb5a`, `8aaf9ef3`, merged `ad990eb3`, migration 067) holds for its case: same token retried, successor never used, one after the other, any number of times (`test_v9`, plus its own shipped tests, which I re-ran). The class is **not** fixed. The live agent list I read on 29 Dec shows Duet's connector as "claude.ai /a/duet AND the shared connector": one agent with two sign-in chains, which is the shape variants v3 and v5 need (PROVEN that it is so listed; that both chains are live is INFERRED).

### Chain of causes
- **Trigger:** Gemini presented a refresh token twice (the log's account; only the Mini's audit log can prove it).
- **Mechanism:** reuse -> `_revoke_chain` (`hub/oauth/service.py:657`) -> `UPDATE oauth_refresh ... WHERE agent_id=?` and `UPDATE tokens ... WHERE agent_id=? AND audience IS NOT NULL`. It gets the `family` but uses it only in the audit row.
- **Root cause 1, blast radius:** since the first version (`f90f264f`, 21 Nov) the unit of revocation is the *agent*, not the *chain*. Access tokens never named their client or chain (`hub/oauth/identity.py` says so). An agent can hold many chains: hub and Brain address, slot and plain address, a second device or account (all claude.ai accounts share one client id), a reconnect. RFC 9700 and Auth0 end the token *family* only ([Auth0](https://auth0.com/docs/secure/tokens/refresh-tokens/refresh-token-rotation.md)).
- **Root cause 2, theft and race look alike:** the new rule tells them apart by "was the successor used?". With two workers at the vendor the successor *is* used within a second, so an ordinary race still reads as theft. Okta answers this with a grace time, 30 s by default, 0 to 60 s ([WorkOS on the race](https://workos.com/blog/oauth-refresh-token-race-condition)).
- **Root cause 3, no "connection ended" event:** only the replay path tells anyone. Expiry, app-side disconnect and a new identity after re-registration are silent.
- **Why nobody noticed:** no alert existed; the connections page shows sign-ins, not use; the daily check rates connectors INFO.

### Reproduction
`uv run pytest -q tests/public/test_repro_B_oauth.py` -> **10 failed, 3 passed**. A failure = the wanted behaviour does not hold.

| Test | Situation | Result on main |
|---|---|---|
| v1 | Two workers; A refreshed and used the new pair, B presents its stale copy | 400, and A's token is dead (401) |
| v2 | Real replay on the `/brain/mcp` chain | the hub connector dies too |
| v3 | Two sign-ins of one agent (second device or account, or a reconnect); replay on the old one | the newer sign-in dies |
| v4 | App disconnects properly (RFC 7009 revoke), owner reconnects, a lagging worker presents the old token | the **new** connection dies, though nothing was replayed |
| v5 | Duet's shape: owner presses "finish move", the old plain connector is still on in the app and refreshes | Duet's **slot** is cut |
| v6 | Refresh token past its 30 days idle | dead for good, no alert |
| v7 | Answer to the first code exchange lost, app retries the code | retry refused, and every other live sign-in of that agent is cut |
| v8 | Client registers itself again (RFC 7591) on reconnect | a **new** agent; persona `alfred` stays bound to the old one. `docs/20` §4 admits this |
| v10 | Two refreshes in the same instant | both get 200, one pair is already dead; the loser's next refresh kills the winner |
| v11 | Registered client row reaches its fixed 365 days and is pruned | a client that must present a secret can refresh **without** one (200) |
| v9, v12, v13 | lost answer x3; one alert per replay; slot address with re-registration | hold |

"Finish move" today is unsafe until this is fixed, unless the old connector is removed in the app first.

Not reproducible here: Gemini's real refresh behaviour, and what Alfred does now. The log says Gemini renews its token but never calls. The same symptom (token refresh on every turn, model says the tool is not connected, no call reaches the server) is reported for **Gemini Enterprise**: [forum](https://discuss.google.dev/t/custom-mcp-connector-token-refresh-fires-on-every-chat-turn-but-the-model-says-the-tool-is-not-connected-no-mcp-call-made/391321). There, authorising again in the chat's source picker, reloading and starting a **new chat** helped. That Alfred has the same fault is INFERRED (different product). A token refresh must therefore never count as "connected and working".

### Variant matrix
| Variant | Verdict | Why |
|---|---|---|
| Gemini (registers itself) | affected | v1, v8, v10. Only one Gemini door is listed today, so v8 did not visibly happen on 27 Dec |
| ChatGPT, Perplexity | affected | same code path; idle expiry most likely for Perplexity |
| claude.ai, Duet, Sage | affected | same path; two accounts share one agent on `/mcp`. Claude refreshes on a 401 and up to 5 min early and waits 30 s ([docs](https://claude.com/docs/connectors/building/authentication.md)) |
| Personas | affected | they fall with their door, all at once |
| Slot addresses | partly safe | survive re-registration (v13); still cut by v3, v5 |
| Two connectors in one app (hub + Brain) | affected | v2 |
| Hub restart, sleep or Funnel drop during a refresh | safe in sequence; affected if two workers retry | v9 vs v10 |
| Mini off for more than 30 days | affected | v6 |
| Rate limit on `/oauth/token` (30/min per address) | unknown | 429 is retryable, but vendor workers share addresses; behaviour differs per vendor |
| Wrong `resource` or `client_id` on a fresh token | safe | refused, nothing revoked (READ) |
| Claude Code on Mini, MacBook, new machine; voice; sdk workers; bridges | not this path | static or session tokens, no refresh. Their expiry is another item |

### Effects
Every persona behind the connector goes deaf at once; doorbells keep ringing "ok"; the owner must reconnect by hand; after re-registration, mail to the old name piles up unread.

### Fix at the root
1. `hub/oauth/service.py`: revoke by **family**. Refresh rows already have `family`, and `token_id` (067) links each access token. Add `family` to `tokens` in a migration so no path has to guess. Presenting a token of a family that is already closed (replay, app-side revoke, finish move): plain 400, no side effect.
2. Grace time for a used token (suggest 60 s): mint a sibling pair and leave the first alive. After it, reuse ends the family. Cost to accept: a thief who acts inside those 60 s is not detected at once. Hash-only storage rules out returning the same answer twice.
3. One function `connection_ended(agent, family, reason)` called on every path (replay, expiry, revoke, superseded). It alerts only when the agent has **no** live chain left, names the personas that fell, and warns some days before idle expiry.
4. Connections page: separate "signed in", "last refreshed", "last real tool call"; "never used since sign-in" after 24 h.
5. Re-registration: give Gemini its own slot address, and let the owner's approval page say "this replaces <agent>" and move the personas.
6. v11: a pruned confidential client is refused, and use extends the row.

Tests: the 13 here, each over the four connector kinds. **Owner's step:** reconnecting in an app, starting a new Gemini chat.
**Confidence:** all variants PROVEN in-process; root causes 1 and 3 PROVEN from code and tests; 2 PROVEN as mechanism, INFERRED as Gemini's real pattern.

---

## Item 6. Duet deaf for 3 days while the doorbells "succeeded"

### Status
Receiver replaced, alarm live (`8437fb21`, `7e675d5d`): a DM alone now interrupts after 15 min (control `test_b0` passes). Not fixed as a class.

### Chain of causes
- **Trigger:** Duet's watcher died. The doorbell works only while the subscribed session lives (runbook). The Claude tool for this also says a PR's events go to **one** session at a time and another can take over only once the first stops, so a stuck holder also blocks a replacement (READ; whether that happened is unknown).
- **Mechanism:** `_github_wake` logs `ok=1` on HTTP < 300. Every ring and retry counted as delivered.
- **Root cause:** a ring has no state beyond "sent". `ok` means "GitHub took it"; nothing in `wake_log` can later say "and nobody came". The only judge is the lapse check, kept for 3 of the wake kinds, which speaks once.
- **Why nobody noticed (PROVEN):** the lapse check existed on 23 Dec (`954a48d2`) and should have fired. It raises `cls=attention.REPORT`, which never pushes, **once** per lapse, until the agent reads. Replaying three days with a dead receiver: **289 rings, 289 ok, one silent line to Ayman**. (Assumes `HUB_ATTENTION=1` on the Mini.) The log's "coming alarm would have caught it" is right for DMs only.

### Reproduction
`uv run pytest -q tests/delivery/test_repro_B_doorbell.py` -> **11 failed, 7 passed**

- **a** the three-day replay above.
- **b the new alarm is muted by the old silent line.** A room post rings and lapses first; then a DM and a message from **Ayman** stay unread for 24 h: only `('report','doorbell_lapsed')`, outage stored with `alerted: False`. Cause: `_said_elsewhere` (`hub/delivery/unread.py`) accepts the lapse as "already told", though it never interrupted. Without the room post the alarm fires. This is a hole in items 1 and 6.
- **c** any call under that name (`presence.heartbeat` in `hub/mcp/keyed.py`) closes the ring as "read" although the DM is unread: `_has_read` accepts a heartbeat. The cursor-based alarm still covers DMs; the retries stop.
- **d** per kind:

| Kind | "ok" means | Dead receiver: retry / owner told | Refused (401): owner told | Proof of life |
|---|---|---|---|---|
| github_comment | GitHub stored the comment | 3 retries + reminder / silent line, once | silent line | cursor or any heartbeat |
| webhook | HTTP < 300 | 3 + 1 / silent line | silent line | same |
| email | Gmail accepted the mail | 3 / silent line | silent line | same |
| routine | HTTP 200; the session id it returns is thrown away | **none / nobody** | **nobody** | none |
| ntfy | server stored it | none / nobody (the reader is Ayman) | **nobody** | none |
| slack, sms (as wake) | can be configured, logged `unsupported_type`, never sent | none / nobody | nobody | none |
| tmux, resume, codex | node says "typed" | node retries refusals; ladder for team members (READ) | codex sign-in only | item 2's area |
| channel | item settled only on proof that it was displayed | ladder (READ) | - | **yes**, the model to copy |
| Slack ring and bridge for Spectre | Slack accepted it | own retry (READ) | expired session alerts | Spectre's reply |

- **8c** a cloud routine cannot have the `routine` wake: `authorize()` refuses any wake for public tier except github_comment, webhook, email. `docs/40` and `docs/hub-agent-guide.md` 3.6 tell the reader to set exactly that.
- **6e** `list_agents` shows an agent with a GitHub, email or webhook doorbell as "on demand (checks when Ayman talks to it)", the same as one with none.

### Variant matrix
| Variant | Verdict |
|---|---|
| Duet, Alfred, Malachi, Halford (cloud, own doorbell) | affected for room posts and for (b); DMs alone safe |
| Room post, cc, thread reply, role address, task card | room posts affected: the alarm looks only at DMs and @mentions (by design, `test_room_chatter_is_nobodys_alarm`). Role and card paths unknown |
| Receiver alive, sign-in dead | alarm names the cause (READ) |
| Receiver alive, plan limit reached or paused | looks the same as dead; `cause()` cannot tell |
| Another chat reads in its place | hub sees "read": undetectable (see personas) |
| Hub restart | ring state survives (`hub_state wake_rings`), PROVEN by the shipped tests |
| Hub or Mini asleep | nothing rings and nothing alarms: item 21 |
| Local Claude Code, any computer | different path (item 2) |

### Effects
Work requests wait unseen, senders think the agent ignores them, retries spend the 30/h cap and GitHub noise.

### Fix at the root
One delivery record for every kind: `sent -> accepted by transport -> seen by receiver -> answered`, where "seen" comes only from the receiver (a read of that seq, a displayed report, or a content-free `ring_id` it echoes), never from a heartbeat.
1. `hub/delivery/wake.py`: `_note_ring` for **all** kinds; keep the routine's session id; `_has_read` = cursor or displayed only. Rename the shown word from "ok" to "accepted".
2. One owner alert per outage, raised by one module. `unread.py` owns it; lapse and ladder report into it. Until then the smallest safe change is that `_said_elsewhere` counts only alerts whose class was INTERRUPT.
3. Repeat a standing outage daily instead of once.
4. Refuse `slack` and `sms` as wake types at configuration. Allow `routine` for public tier when an admin sets it.
5. Switch the daily reachability probe from shadow to on and include every cloud agent with a doorbell; it is the only test of a receiver before real mail is lost.
6. Receiver side: a fresh run per ring (routine or label) instead of one long-lived session removes the single point of failure.

**Owner's step:** Duet's own receiver and its Claude settings. **Confidence:** PROVEN except where marked.

---

## Item 8. Duet's scheduled check couldn't post

### Status
Open. #7868 is in a direct room I may not read; #ops and #general hold nothing about it (PROVEN, searched). So the exact cause is **not established**. What the hub would have done is.

### What the hub does (PROVEN, `test_8*`, real public endpoint, OAuth token)
| The run ... | Hub answers | Trace |
|---|---|---|
| signed in, names persona, posts to its room | ok | yes |
| does not name the persona, posts to a room | 403 "not a member of this room"; does not mention the persona | audit |
| does not name the persona, sends a DM | **ok, but from the connector's id**; answers go to an inbox Duet never reads | audit |
| hub paused | 503, not queued | audit |
| access token over 1 h old | 401; the app must refresh | audit |
| DM chain already at hop 6 | **409** after 3 exchanges each way, also for the run's result | audit, silent line |
| makes no call at all | nothing | **none** |

The hop case resets after 30 min of silence with `HUB_COMMS_V2_CHAINS=1`, so a morning run would normally pass (READ). Quiet rules stop rings, not posts (READ). Rate limits are shared by a connector and all its personas (120 calls and 30 sends a minute; unlikely here).

### What a scheduled cloud run is (READ, vendor docs)
- It "can use the connectors on your account, except any tools you turned off"; a tool set to **Always ask** makes it "wait for your answer or finish without the tool"; "scheduled tasks go on without it" ([Claude scheduled tasks](https://claude.com/docs/cowork/scheduled-tasks.md)).
- "The fired prompt is therefore not live user input and can't act as approval or consent"; a classifier allows or blocks each action; a **Succeeded** run may still have "missing connector tools" that show only in the transcript ([Claude Code routines](https://code.claude.com/docs/en/routines.md)).
- A schedule can be stored with **no connectors** (the scheduling tool warns about it).
- `send` is advertised with `readOnlyHint: false` and no `destructiveHint` (PROVEN, `test_8d`). Left unset, that reads as *destructive* (the hub's own comment in `hub/mcp/hub.py` says so for Gemini), which invites a block or a question with nobody there.

### Most likely cause (INFERRED)
"Couldn't be posted and was held until later" fits a run that had a result and was not allowed, or not able, to call `send`, better than a hub error. Two candidates: (1) the Claude side held the write because no person was present; (2) the hub connector was not attached to that run. The log's guess ("no working hub connection") is (2). **What settles it:** the hub audit log for 27 Dec. A refused call = hub side, with the reason. Only reads = (1). Nothing = (2) or signed out.

### Root cause of the class
A scheduled run is a second, unattended client of the same connector, but neither side models it: no identity of its own, no declared "result due by", no fallback. Its failure can only be told through the very channel that failed.

### Variant matrix
| Variant | Verdict |
|---|---|
| Duet, Sage, Alfred scheduled runs (Claude cloud) | affected |
| ChatGPT | write actions need confirmation by default ([docs](https://developers.openai.com/api/docs/guides/developer-mode.md)): affected |
| Gemini | "requires manual confirmation before any write action" ([help](https://support.google.com/gemini/answer/17209137)): affected |
| Perplexity | unknown |
| Second account or changed plan | affected: connectors, approvals and limits belong to the account |
| Scheduled jobs on the Mini (self-test, librarian) | other path: static tokens, no approval step; safe from this |
| Hub down or paused at run time | affected: no retry queue on the caller's side |

### Fix
1. Hub: an **expected report** (agent, schedule, deadline). Missing at the deadline = one alert with the cause the audit log shows. Needs no cooperation from the vendor, so it covers every row above.
2. Hub: annotate `send`, `ack`, `react`, `set_status` with `destructive_hint=False` (`hub/mcp/hub.py`): they add, they delete nothing.
3. Hub: when a connector with personas calls without one, say so in the error, and on a DM return a warning or refuse (owner's choice).
4. Runs: start with `whoami(persona)`, use `client_msg_id` so a later retry cannot double-post, and put an unsent result where the next run looks first.
5. Consider a run that only *reads* and is rung by the hub, so posting happens in a session that may post.

**Owner's step:** allow the hub's `send` for scheduled runs and check the connector is attached. **Confidence:** hub behaviour PROVEN; cause INFERRED; not reproducible here without the run.

---

## Item 9. Malachi can't download hub attachments

### Status
Open. Not ChatGPT-specific: all four connector kinds get byte-for-byte the same treatment (sizes differ by 26 bytes). Membership and persona work: a persona in the room that names itself gets the file.

### What each connector gets (PROVEN, `test_9a`, public endpoint, same table for chatgpt, claude_app, gemini, perplexity)
| File | Type as uploaded | Arrives as | Answer size |
|---|---|---|---|
| 5 KB .txt, .md; 9 KB .py; .patch; .sh | text/... | text | about 2.1 to 3.2 x the file |
| .jsonl, .toml | application/octet-stream | **base64** | 2.8 x |
| .yaml, .sql | application/yaml, application/sql | **base64** | 2.7 x |
| 99 KB text | text/plain | text | **198 KB** |
| 120 KB and 250 KB text | text/plain | **base64** | 320 KB, 667 KB |
| 300 KB text, 2 MB zip | - | refused, 413 | - |
| 60 KB .png | image/png | **base64 inside a text block** | 160 KB |
| 200 KB .pdf | application/pdf | base64 | 534 KB |

11 of 16 are not usable by a chat model. My bar was: arrives as text and the answer is under 100 KB; the 99 KB text is the one that fails on size alone.

### Answers to the questions asked
- **Does the general output limit cut a file below 256 KB?** No. `MAX_OUTPUT_CHARS` (60,000) is applied to message lists only; `get_attachment` never uses it. The opposite is the problem: the hub sends up to 667 KB. Claude documents a maximum of about **150,000 characters** per tool result in its apps and 25,000 tokens in Claude Code ([docs](https://claude.com/docs/connectors/building.md)). So the documented 256 KB cannot arrive there.
- **Why more than the file?** base64 adds a third, and every answer is sent **twice**: in `content` and in `structuredContent` (PROVEN, `test_9g`: 4,234 + 4,158 bytes for a 3 KB image).
- **REST?** Not public by design: `/v1/attachments/...` is 404 on the public host, and the connector's token is 401 on the private one.
- **Upload?** Cloud agents have no way at all to attach a file; `send` tells them to use a REST path they cannot reach.

### Chain of causes
- **Mechanism:** `hub/mcp/tools.py` `get_attachment`: text only when the *declared* type starts with `text/` or is JSON **and** size <= 100 KB, else base64, else 413. The type is a guess from the file name on the sender's computer (`hub_channel/link.py` `mimetypes.guess_type`), so it can differ by machine.
- **Root cause:** attachments were designed for two readers, a browser and an agent on the hub's own disk ("the path is the way in"). For everyone else the answer is raw bytes in a form no model can read, and no step checks that the *recipient* can open what the *sender* attached.
- **Why nobody noticed:** upload and send say 201. The recipient's failure reaches nobody.
- **ChatGPT on top of it (READ):** users report file-read tools returning `{}` in ChatGPT since 15 Oct 2026 ([1](https://community.openai.com/t/chatgpt-mcp-file-reads-return-empty-objects-across-gitea-and-nextcloud-integrations/1406893)), and OpenAI support says image blocks are "not guaranteed" to reach the model; it reads text and `structuredContent` ([2](https://community.openai.com/t/chatgpt-connector-returns-empty-for-mcp-tool-results-with-type-image-while-same-tool-works-in-mcp-inspector/1375446)). The hub sends both text and `structuredContent`, so the first may not apply. Which one hit Malachi needs the audit log.
- **Tried to disprove:** a stale ChatGPT tool list (it must be refreshed by hand) would explain it too. `get_attachment` is from 24 Nov, `persona` from 28 Nov, and Malachi passes `persona`, so its list is newer than both. Unlikely.

### More ways to fail (PROVEN)
- **No persona named:** "404 attachment not found" for a file that exists; the message id instead of the attachment id gives the same words (`test_9b`).
- **Compact lists show only `att:<id>`**, without name, type or size, and the format's own legend never explains `att:` (`test_9c`).
- **Send-only forwarding** (e.g. a file to `jarvis-mini`): the reader is told "1 attachment(s) on the original, id ..." and gets 404 for both the file and the original (`test_9e`).
- **Another computer:** a local agent on the MacBook gets only `path`, on the *Mini's* disk, for every image, PDF, other binary and any text over 100 KB (`test_9f`).

### Variant matrix
| Variant | Verdict |
|---|---|
| ChatGPT, Claude apps, Gemini, Perplexity | affected, same table |
| Claude Code on the Mini | safe (path + Read tool) |
| Claude Code on the MacBook or a new machine | affected |
| Voice (Jarvis) | affected: no `get_attachment` in its three tools; a file is not even mentioned (READ) |
| Spectre over Slack | affected: Slack files are noted as "not bridged" (READ) |
| Halford (webhook, external tier) | same code as the connectors (READ) |
| DM, room, thread | same; role address refuses files by design |
| Slow network, sleeping Mini | large answers more fragile (INFERRED) |

### Fix at the root
One `readable form` step in the hub, made at upload and used by every reader:
1. `hub/messages/attachments.py`: decide text by **content** (valid UTF-8, no NULs), not by name. Extract text from PDF. Make a small preview for images.
2. `get_attachment(id, offset, limit)`: text in pages, each answer sized for the smallest client (suggest 40,000 characters), with `total` and `next_offset`. Never return base64 to a chat model unless asked. Send file text once, not in both halves (check each client: ChatGPT may need `structuredContent`, so keep the short facts in both).
3. Images: an MCP image block for Claude, plus a text line for ChatGPT.
4. **Tell the sender:** at send, compare each file with each recipient and answer "malachi cannot open bundle.zip (2 MB, binary)". This turns a silent loss into a visible one for every future kind.
5. Local agents: return `path` only when the caller's machine is the hub's; otherwise the paged form or `hub_channel` downloads it.
6. Forwarding: give the reader access to the original's files.
7. Upload for cloud agents: a small `attach_text(name, text)` tool within the 64 KB request limit.
8. Compact line: `att:<id>(spec.pdf,application/pdf,200KB)` with the name cleaned like other peer text, and a line in the legend. 404s say "not found, or not visible to <who you are now>".

Not a way out for now: Claude's own file transfers work only for connectors listed in its public directory; for one added by address Claude "removes any files from its tools' results" ([docs](https://claude.com/docs/connectors/building/files.md)). A public signed download link would be new exposure on the Funnel and is the owner's decision; 1 to 4 do not need it.

**Owner's step:** refresh the connector's tool list in ChatGPT after the change. **Confidence:** hub behaviour PROVEN; Malachi's exact error INFERRED.

---

## Separate: one chat can pass as another persona (description only)

PROVEN (`test_imp`): a chat behind the same connector that passes `persona: "duet-persona"` reads Duet's DMs, moves Duet's read mark, and sends as Duet. The audit row says only "via <connector>", the same as for the real Duet. Leaving the name out acts as the connector itself.

- This is documented and was chosen on 28 Nov ("a label ... not a wall", `docs/20` §4; `CLAUDE.md`), because Claude refuses to pass keys.
- **What is new is what now leans on it:** the unread alarm, doorbell lapse and "seen" all treat the name as proof. One wrong chat reading as Duet marks Duet's mail read, so the alarm stays silent and the mail is lost. It also weakens every "agent X agreed" on a task or review.
- It can happen without intent: a copied Instructions line, a chat in the wrong project, a scheduled run of another agent. Rate limits are shared, so one chat can also use up the others' budget.
- Reach: only personas of the **same** connector. Sage has its own (`cloud-sage`), so Duet's chats cannot name it, nor the reverse. No persona can gain owner trust.
- Facts for a later design: a slot address per important persona is a real boundary the hub already has, as long as only that chat has the connector switched on. ChatGPT sends an anonymous conversation id with each call (`openai/session`) but says never to use it for authorization ([reference](https://developers.openai.com/apps-sdk/reference.md)); it could still flag "this name was used from a new chat". I found no equivalent for Claude or Gemini.

---

## What I need from the Mini (read-only)

1. Audit rows for the Gemini connector, 20 to 27 Dec: `oauth.*` actions with times (item 5: retry or race? how far apart?).
2. For Duet: `wake_log` count by ok/error 23 to 26 Dec; the time and class of its `doorbell_lapsed` line; whether `HUB_ATTENTION` is 1.
3. For Duet's connector and persona on 27 Dec: every `mcp.*` audit row around the morning run, with `ok` and `error` (item 8).
4. For `malachi` and `oauth-chatgpt-com-a812`: `mcp.get_attachment` rows on 27 Dec with the error, plus name, type and size of those files (item 9).
5. Live chains per agent and address (counts only), above all `oauth-claude-ai-cb7f`; and please do not press "finish move" for Duet before item 5's fix.

## How to rerun
In `/home/user/inv-B` (uncommitted tests):
```
uv run pytest -q tests/public/test_repro_B_oauth.py        # 10 failed, 3 passed
uv run pytest -q tests/public/test_repro_B_connector.py    # 17 failed, 2 passed
uv run pytest -q tests/delivery/test_repro_B_doorbell.py   # 11 failed, 7 passed
```
Two of the connector failures are statements about design, not bugs: `9d` (REST is private on purpose) and `8b` (the loop breaker did its job; the point is that a result can be caught by it). The passing `test_8_a_scheduled_run_posts` and `test_imp` print behaviour rather than judge it.
