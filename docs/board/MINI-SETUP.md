# What the Board needs on the Mini
One section per part, filled in by the part's branch. The lead does these steps; steps marked **Ayman** need Ayman. Everything is off until it is switched on here.
No part needs a new program or LaunchAgent unless its section says so. `DB` below is `$HOME/Library/Application Support/agent-infra/hub/hub.db`; the proof commands only read.

A switch in `hub_state` works without a restart and wins over the setting:
```sh
sqlite3 "$DB" "INSERT INTO hub_state(key,value,updated_at,updated_by) VALUES ('board_mode','shadow',strftime('%Y-%m-%dT%H:%M:%fZ','now'),'ayman') ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at"
```

## A: who owns what
Not handed in yet.

## B: Home and projects
Not handed in yet.

## C: sources
Migration `082_board_sources.sql`. No new program: the hub's own collector loop reads the sources.

| Setting | Default | Meaning |
|---|---|---|
| `HUB_SORTER` (hub_state `sorter_mode`) | `off` | a source is read for sorting only while this is not `off` and an account is chosen |
| `HUB_DRIVE_OWN_ACCOUNTS` | empty | whose Drive edits are no news (the hub's own service account). Empty = read from the service account's key file |

**Google Cloud (Ayman), once for all sources,** signed in as the account that owns the project of the hub's OAuth client:
1. console.cloud.google.com, choose that project at the top.
2. APIs & Services > Library > search "Google Drive API" > Enable. Look there too that "Gmail API" and "Google Calendar API" say Enabled.
3. Google Auth Platform > Audience: the publishing status must be "In production" and the user type "External" (else the Business account cannot sign in, and in "Testing" a sign-in ends after 7 days). Checked against Google's help pages on 2026-12-29; the menu names may move.
4. If the Business account is a Google Workspace one and the sign-in says "blocked by your administrator": admin.google.com > Security > Access and data control > API controls > Manage app access, and allow the app by its client id. (From memory, not checked.)
**Sign-ins (Ayman, on the Mini, once each, in the repo folder).** One read-only scope per token; the script refuses anything more:

| Source | Command | Scope | Keychain item |
|---|---|---|---|
| Personal Gmail, Calendar | already signed in for the collectors | `gmail.readonly`, `calendar.readonly` | `agent-hub-collect-gmail`, `agent-hub-collect-calendar` |
| Business Gmail | `uv run python scripts/board_connect_google.py gmail business` | `gmail.readonly` | `agent-hub-collect-gmail-business` |
| Google Drive | `uv run python scripts/board_connect_google.py drive personal` | `drive.readonly` | `agent-hub-collect-drive` |

**Switch on:** Board > Settings (`/dashboard/board/settings`), Connect. It shows the command while the sign-in is missing, and connects by itself afterwards.
**Proof:** `sqlite3 -readonly "$DB" "SELECT s.id, s.state, c.last_ok, c.alarm FROM sources s LEFT JOIN collectors c ON c.name=s.collector"` shows `on`, a `last_ok` of the last minutes (UTC) and `0` for each connected source.
**Off again:** Disconnect in Settings: reading stops at once, and it offers to delete what was stored. The token stays in the Keychain; to end it, remove the app at myaccount.google.com/permissions and `security delete-generic-password -s <item>`.

## D: the sorter
Not handed in yet.

## E: iMessage
No migration, no new program: the hub's own collector loop looks at Apple's database every 30 s, read only (`hub/sources/imessage.py`).
Only the chats ticked in Settings are read, from the moment of the tick. Messages has to be signed in on the Mini.

| Setting | Default | Meaning |
|---|---|---|
| `HUB_IMESSAGE_DB` | `~/Library/Messages/chat.db` | leave it |
| `HUB_SORTER` (hub_state `sorter_mode`) | `off` | as in C: messages are read for sorting only while this is not `off` and an account is chosen |

**Permission (Ayman, once): Full Disk Access, for the program of the HUB.** launchd starts the hub as `uv run ... python -m ops run hub`
(`integrations/launchd/prod/service.plist.tmpl`), and in the end the deploy folder's `.venv` Python opens the file.
1. Find that Python (Board > Settings > Choose chats shows the same path while permission is missing):
   `"$HOME/Library/Application Support/agent-infra/deploy/.venv/bin/python" -c 'import os,sys;print(os.path.realpath(sys.executable))'`
2. System Settings > Privacy & Security > Full Disk Access: press +, then Command-Shift-G, paste the path, add it, switch it on.
3. `scripts/prod.sh restart hub`, then press Choose chats. If it still says the hub may not read Messages, add `uv` the same way
   (`readlink -f "$(command -v uv)"`, or the path the page shows) and restart again: macOS often counts a background program's
   access to the program launchd started. **Not tried on a Mac**: which of the two it needs is for the first run to show.

Full Disk Access goes to a program, not to the hub: whatever else that Python (or `uv` under launchd) runs can read the same files.
A newer Python has a new path and needs the permission again.

**Switch on:** Board > Settings, iMessage group chats: Choose chats, tick them, press Connect.
**Proof:** `uv run python scripts/board_check_messages.py --hub-db "$DB"`. It prints numbers and dates only. A good answer:
```
The hub's own answer (from hub.db):
  source: on; chats ticked: 2
  last time the hub opened Messages: 2027-01-05 10:04 Chicago -> it could read it
  last complete pass: 2027-01-05 10:04 Chicago; alarm: no
This program (its own permission, NOT the hub's):
  opens Messages: yes
  chats: 41; newest message: 2027-01-05 09:58 Chicago
  newest 12 messages of the ticked chats since they were ticked: 3 with plain text, 9 read from attributedBody, 0 only an attachment, 0 not readable
```
The second half is about the Terminal it runs in, which has its own permission: the lead's terminal cannot read Messages, so there it
ends with `opens Messages: no, no permission (Full Disk Access)` and exit 1, while the first half still shows the hub's answer. The
counts of the second half need a Terminal with Full Disk Access; many `not readable` there would mean the text parser does not fit
this macOS. While sorting is off no pass runs: then "the hub opened" is from the last Choose chats.
**Off again:** Disconnect in Settings (or untick the last chat): reading stops at once; Delete stored removes the ticks and what waited.
To take the permission back, remove the programs from the Full Disk Access list.

## F: the trial
Not handed in yet.
