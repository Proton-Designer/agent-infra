# Lead's team vs Sage's team: comparison of the two issue investigations, 29 Dec 2026

Ours: `lead/issue-findings` @853f206a (eng1.md, eng2.md). Sage's: `sage/issue-findings` @46adad75 (FINDINGS.md wins where a review corrected it).
Rule for settling: a test or a log line, not who argued better.

## Agree (same cause, same evidence)
| Item | Both found |
|---|---|
| Duet deaf (S6 / e1-2) | HTTP 201 counted as "rung"; the lapse line comes once and never pushes |
| Late wakes (S7 / e1-3) | the hold goes by wake type; `webhook` missing from the no-hold list |
| Duet's scheduled post (S8 / e1-4) | only reads reached the hub, one 404 for room `tenure`, no send attempted; the rest is only visible in the run itself |
| Alfred (S5 / e2-2) | a replayed refresh token revokes the whole chain; no alert when an agent's last chain ends |
| Jarvis (S4 / e2-4) | send-only/reader is set by hand per id |
| Forgotten card (S12b / e1-5c) | the sweep cannot see queued test jobs (Sage: and four other waits the hub already stores) |
| MacBook silent (S18 / e1-8) | vitals.py treats a laptop like a server; sleep is a state, not an alarm |
| Pipeline (S19 / e2-7) | one transition table incl. park; blocked cards are skipped by every check; no 7-day filter |
| Persona spoofing | a persona is a name in the arguments; only something per chat fixes it (we reproduced it, Sage described it) |

## Differ, and how it settles
| Item | Ours | Sage's | Settled |
|---|---|---|---|
| 2 retries vs shown | ladder fixed, log stale | ladder fine; the wake dispatcher's held and `_pane_not_ready` rings read only the read mark; a cloud agent's heartbeat stops retries with mail unread | **Sage**: three failing tests (2a held, 2a wake_unread, 2b). We read only the ladder |
| 12a false "N for you" | two definitions of "for me" (peek vs mentions_only waiter) + push race | the doorbell polls with its own `.since`, and `fetch_inbox` then ignores the read mark (`COALESCE(:since, last_read_seq)`) | **both real, separate paths**. Sage's is a hook-replay test on the real script; ours is a live-data repro (#9105/#9107, 06:51Z). Sage's `waiting_for(agent)` fix covers both if the push race is in it: a message pushed seconds ago counts as handed out |
| 1 alarm fix | judge on "acted", repeat daily | one `received()` predicate for alarm, held rings, retries, lapse; heartbeat never counts | **compatible**; take Sage's predicate, plus our repeat-while-open |
| 6 fix | ring id + receiver confirm (handshake) | "told" only when an alert really interrupted; push retried | **both needed**: Sage's stops false "already told"; the handshake is what proves a doorbell receiver is alive. Handshake is the bigger change; second step |
| 21 outside alarm | Healthchecks.io (needs his account) | ntfy delayed "dead-man" push from the hub, then an outside check | **Sage's first, no account needed.** Check: ntfy's 250 messages/day/IP cap (verified 28 Dec). A 5-minute re-arm is 288/day, over the cap, so the re-arm must be ≥ 6 min or share the cap budget with other pushes |

## Only ours (Sage has not got these)
1. **An outage opened in shadow mode never alerts** (`unread.py:288-303`). REPRODUCED. Live: `alfred` and `team-provisioner`, open since 27 Dec, `alerted:false`. Sage's item 1 does not list it.
2. **Every DB read takes the write lock** (`hub/db/conn.py` `_reading`); one 5 s stall gives 500s and skipped wake ticks; the log names the last writer, not the holder. REPRODUCED. Sage lists the log line as "not looked into". This is our biggest risk and explains AGENT-CARDS-500.
3. **Room addressing ON would lose Ayman's untagged posts, and a mentions_only read moves the cursor past unreturned messages** (the second one happens today in `mentions` rooms). REPRODUCED. Sage's `fetch_inbox` fix touches the same line: one owner for `inbox.py`.
4. **Voice agent on the public endpoint gets the whole reduced tool set** (`hub/mcp/hub.py:190-195`). REPRODUCED.
5. **Load flakes: no browser test is marked `serial`**, so real browsers run inside `-n 5`. Traced.
6. Loop-breaker notices repeat per agent pair (owner-push noise).

## Only Sage's (we have not got these)
Held rings live only in memory (a deploy loses them); thread replies missing from the no-hold list; refused calls leave no audit row; Ayman's own message during an open outage is silent; ntfy push tried once; Malachi never called `get_attachment` (PROVEN) and the `att:<id>` line names no tool, 11/16 files arrive as base64; test-evidence rows can be lost (3); typing merges (13); curtain (14); queue waits with no deadline (15); ULM containers (16); Linux test failures incl. `SSH_CONNECTION` under bash 5 (17); Brain indexer gets 403 and swallows its own alarms (20). Sage covered 21 items; we covered about 15, deeper on DB, inbox and console.

## Proposed split (by file, so no two teams edit one file)
**Sage's team:** `hub/delivery/{wake,ladder,unread,ring_retry,channel_state,receipts}.py` (the `received()` predicate; held rings kept; our shadow-outage repro goes in as a test), `hub/oauth` (revoke by family), `hub/messages` + attachments line, `hub/machines`, `hub/teams` pipeline + migration 075, outside alarm (ntfy dead-man + `/readyz`).
**Lead's team:** `hub/db/conn.py` (read connection, holder in the log, retry skipped tick), `hub/delivery/{inbox,addressed}.py` + `_mark_read` in `hub/mcp/tools.py` (room-addressing prerequisites AND Sage's `fetch_inbox` read-mark fix, one owner), `integrations/claude-code/plugin` hooks (false counts, typing 13), `hub/mcp/hub.py` endpoint choice (voice), tests/load (`serial`, agent-job queue deadline 15), mac-control curtain (14), Linux portability (17), Brain indexer route (20).
**Shared, in order:** `hub/mcp/tools.py` beyond `_mark_read` (Sage first). Every merge goes through the Mini's ship check; the other team reviews.
**Order:** DB read connection and shadow-outage alert first (both live harm today), then `received()` + held rings, then the rest.
