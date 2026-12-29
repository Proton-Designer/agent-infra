# Sage's findings against the lead's (853f206a), 29 Dec 2026
| Item | Same cause? | Difference, and what settles it |
|---|---|---|
| 1 silent agents | yes: no proof of receipt | **Lead only:** an outage first seen while the alarm was in trial mode never alerts after switching on, live now for alfred and team-provisioner (reproduced by both engineers). Accepted. Lead: shown-then-hung session is never reported: accepted, needs a sign-of-life rule. Lead wants a daily repeat: as a digest line, not a push (a dead address would ring for ever). **Sage only:** false alarms (mention read by wait, answered mail), thread replies, failed push, own message during an outage: tests in findings-A |
| 2 retries and shown | yes, both say the ladder is fine | Sage adds the opposite fault: a heartbeat stops the retries (test) |
| 4 Jarvis | yes | Lead adds: voice kind should be send-only by default; osascript hangs. Sage adds: thread replies lost |
| 5 Alfred | yes for the case seen | Settled by the live rows: gap 27 min 52 s, successor unused = lost answer. A grace time is not needed. Lead calls the two-copies case "by design"; Sage's tests show one stale copy also ends OTHER sign-ins of the agent. "Alfred still not calling" is out of date (calls on 28 and 29 Dec) |
| 6 Duet | yes | Real numbers from the lead: 88 rings ok, one line to Ayman, then silence. Matches Sage's replay in kind (its 289 was a simulation). Fix: lead wants a confirm call per ring; Sage uses the read itself as the confirm, which needs nothing from the receiver. A ring is only sent while something is unread, so an unread message after K rings IS the missing confirm |
| 7 late wakes | yes | Lead's live timing: none above 75 s. Sage adds lost rings (deploy, one error, wait on another room) with tests |
| 8 Duet's run | yes: nothing refused by the hub | Hub log has no failed send between 10:31 and 18:21Z on 27 Dec, so also Sage's "refused without an audit row" is out. The block is before the hub. Needs one scheduled test run on Duet's account |
| 9 Malachi | yes: no hub refusal, never called | Lead: cause unverified. Sage: the line a cloud agent sees has no name and no way named to open it (shown). One call by Malachi settles it |
| 10 double alerts | yes | Sage lists more pairs (tests). Lead adds loop-breaker notices per pair |
| 12a false count | **two different causes, both real** | Sage: the doorbell's own cursor ignores the read mark. Lead: the waiter counts rooms where the agent hears everything, the hook does not; plus a race of seconds with the push. All three get a test |
| 12b forgotten card | yes | Lead wants the queue reported to the hub; Sage reads the queue folder on the hub's own machine. Same result there; other machines need the report |
| 18 MacBook | yes | Same fix |
| 19 pipeline | yes | Lead's live counts: backlog to review refused 13 times (most frequent), 693 finished cards, 550 older than 7 days. So the list query that cuts at 500 before it filters hides open cards today. Hand-in from the backlog is added |
| 17 tests | partly | Lead: browser tests without the serial mark, fixed waits. Sage: 12 causes on Linux. Both kept |
| 15 memory | partly | same facts |
| 3, 13, 14, 16, 20, 21 | only Sage | The lead's team did not cover these. They need a check on the Mini |
| Database lock | only lead | Every read takes the write lock (hub/db/conn.py). Sage found a slow receipt scan in the ladder on a made-up database; on a copy of the real one the sweep takes 20 ms, so that scan did not cause 29 Dec |
| Room addressing | only lead | A mentions-only read marks messages read that it did not return; happens today in #general and #ops. A variant of item 1 |
