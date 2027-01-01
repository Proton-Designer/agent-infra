# Between the Brain and the hub

The indexer is a member of no shared room, on purpose (SELFCHECKS): its posts to `#brain-updates` and `#ops` get 403. Nothing may depend on them. Until 29 Dec 2026 two things did: the librarian's trigger, which therefore never fired, and the indexer's own two alarms, which nobody got. Both now have a direct route, checked by identity (`HUB_LIBRARIAN_UPDATES_SENDER`, default `brain-indexer`), with the hub token the indexer already has (scope `hub:send`).

## What the indexer must send (brain side: `brain/events.py`, `brain/alerts.py`)
**1. After a batch with changes**, in place of the post to `#brain-updates`:
```
POST {BRAIN_HUB_URL}/v1/brain/changes
Authorization: Bearer <the indexer's hub token>
Content-Type: application/json

{"created": 3, "updated": 2, "deleted": 1}
```
Whole numbers, 0 to 100000, each may be left out. Counts only: no title, path or id. Answer 200 `{"counted": 5, "waiting": 17}` (deleted notes need no review). On any other answer, or none, keep the counts and add them to the next batch: a second count is harmless (one pass more), a lost one is a pass that never comes.

**2. When Google refuses the sign-in**, in place of `Alerts.auth_expired` posting to `#ops`:
```
POST {BRAIN_HUB_URL}/v1/brain/notices
{"kind": "auth_expired", "value": 1}
```
**3. When polling Drive has failed three times in a row**, in place of `Alerts.poll_failed`:
```
POST {BRAIN_HUB_URL}/v1/brain/notices
{"kind": "polling_failed", "value": 3}
```
`value` = failures in a row. Same headers as above. Send no error text: the words are fixed on the hub. Repeating it every hour while it lasts is fine: the hub tells Ayman once a day per kind and answers `{"posted": false, "already_told": true}` for the rest. `HubEvents.notice(kind, {"value": n}, [])` already makes this request.

**4. `Alerts.recovered`** posts to `#ops` too and is refused like the others. It needs no request: the daily notice stops by itself. Clear the memory of what was said (`_last`) and send nothing.

Where: `brain/indexer.py` calls `events.batch_summary` after a batch and `alerts.recovered`, `auth_expired`, `poll_failed` in its polling loop; `brain/service.py` makes the one `HubEvents` for both.

Request 1 is sent since item 15 (`HubEvents.batch_summary`); notes under `_Agents` are not counted; it is off until `BRAIN_REPORT_CHANGES=1`.

**About the librarian.** The day the counts arrive, its trigger works for the first time: a pass after 10 changed notes, or every 4 hours with at least one, its own edits included, and Jarvis writes notes daily. That is usage. `tests/auth/test_services_channels.py` kept the indexer from waking it on purpose. With `HUB_LIBRARIAN_GATE=1` a pass also waits for free usage. Leave the switch off to have the two alarms alone.

`auth_expired` may ring his phone (not in his quiet hours, and within the day's budget), because only he can sign in. `polling_failed` is a line in his system DM.

## What happens with the counts
They wait in `hub_state` (`librarian_changes`) until a librarian pass is due: 10 changes, or 4 hours with at least one, or the quota gate (`HUB_LIBRARIAN_GATE=1`). The gate's log says when the indexer was last heard: `no work: no changed note reported since the last pass (last report of the indexer: never)`.

## Which projects have no note, or an old one
`GET /v1/brain/gaps` (owner or admin) compares at once and writes nothing: teams that are not archived, active goals, and ventures and projects in the facts that have not ended, against the notes. "Old" = more than 7 days behind the newest thing that happened to the project on the hub.

`HUB_BRAIN_GAPS=on` (off by default) compares once a day and puts at most one line a week into the daily digest (`HUB_DIGEST_AT`): `Brain, no note: FlowMetric, Home Base; note older than the work: Agent Hub.`

The notes come from brain-mcp's `graph_snapshot` with the console's read-only token (`<data>/secrets/console_brain_token`). When they cannot be read, or not all of them, the answer says why and calls nothing missing.

**What the Brain has to add for a sure answer** (it works without, less well):
- `aliases` (list of strings) on each node of `graph_snapshot`. Today only titles are compared, so a project whose note has another title counts as "no note".
- `modified` should mean the last change of the note's text. Today it is Drive's `modifiedTime`: a tag edit makes an old note look new.
- Notes in a domain the console token may not see count as missing. Give that token every domain a project's note can be in.

A project that is neither a team, a goal nor a fact on the hub cannot be seen here.
