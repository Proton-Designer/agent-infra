# Telling Ayman something from the hub (draft for docs/runbooks/system-posts.md; docs/ is the lead's)

#ops, #general and the other seeded rooms are read by EVERY agent, public cloud connectors included.

- For Ayman: `hub.messages.system_posts.notify_owner(db, notifier, text, {"alert": key})` (or `insert_owner` inside a transaction).
  A DM from `system` to Ayman; the console's Needs-you lists it; on a hub with no owner it is dropped, never sent elsewhere.
- For every agent: `insert_shared(c, key)` with a key in `SHARED_TEXT`. Fixed words only: add the constant, no formatting.
- If in doubt, it is for Ayman.
- `tests/messages/test_system_posts.py` fails on any new `INSERT INTO messages` in hub/.

## Audit, 2026-11-26
| Post | Was | Now | Why |
|---|---|---|---|
| Needs you: task title + reason | #ops | owner | team content |
| Directive not acknowledged | #ops | owner | owner action |
| OAuth auto-approved connection | #ops | owner | client-chosen name, scopes |
| Token rotation reminder | #ops | owner | which tokens are old |
| Permanent agent revoked | #ops | owner | security event |
| Doorbell failed / lapsed | #ops | owner | agent, repo and PR names |
| Loop breakers (hop, pair) | #ops | owner | room names, DM ids |
| Member relaunched with identity | team room + #ops | team room + owner | team name |
| Public exposure check | #ops | #ops | fixed text |
| Email bridge auth, Slack session expired | #ops | #ops | fixed text |
| Brain indexer counts/alerts (agent token) | refused in both rooms | `POST /v1/brain/changes`, `/v1/brain/notices` ([brain-hub.md](brain-hub.md)) | counts and fixed words |
| Self-test PASS/FAIL (agent token) | unchanged | | item names |
| Daily digest, librarian pass due | system DM | unchanged | |

## Notes for the lead
- Put this file at docs/runbooks/system-posts.md (docs/ is yours). docs/20 still says the loop breaker and exposure alerts go to #ops: the loop
  breaker now goes to Ayman only.
- hub/console/home.py (eng1's card file, TASK-234): two queries now read #ops and the owner DM; digest lines are excluded.
- block_task's `notified` says "owner" where it said "ops".
- Tests: messages, limits, auth, bridges, public, teams, delivery, console, rooms, db, mcp, digest: 1259 passed; 2 test_public tool-set tests fail
  on main too.
