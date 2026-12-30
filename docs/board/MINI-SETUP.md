# What the Board needs on the Mini
One section per part, filled in by the part's branch. The lead does these steps; steps marked **Ayman** need Ayman. Everything is off until it is switched on here.
No part needs a new program or LaunchAgent unless its section says so. `DB` below is `$HOME/Library/Application Support/agent-infra/hub/hub.db`; the proof commands only read.

A switch in `hub_state` works without a restart and wins over the setting:
```sh
sqlite3 "$DB" "INSERT INTO hub_state(key,value,updated_at,updated_by) VALUES ('board_mode','shadow',strftime('%Y-%m-%dT%H:%M:%fZ','now'),'lead') ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at"
```

## A: who owns what
Migration `080_board_domains.sql`. No program, no sign-in, no file permission.

| Setting | Default | Meaning |
|---|---|---|
| `HUB_BOARD` (hub_state `board_mode`) | `off` | `off`: the new pages answer 404 and nothing changes. `shadow`: "Who owns what" is at `/dashboard/board/owners` beside the present Board. `on`: the new page takes over |

**Switch on:** `board_mode` = `shadow`, then open `/dashboard/board/owners` once (that writes the first domains) and set the owners.
**Proof:** `sqlite3 -readonly "$DB" "SELECT count(*) FROM domains"` gives a number above 0 once the page was opened. "no such table" = the migration did not run.
**Off again:** `board_mode` = `off`. What was set stays stored.

Good to know: what a category "does" (alert, board, digest) is stored and shown, but nothing acts on it before projects and the sorter are joined.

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
| Personal Gmail | `uv run python scripts/board_connect_google.py gmail personal` | `gmail.readonly` | `agent-hub-collect-gmail` |
| Personal Calendar | `uv run python scripts/board_connect_google.py calendar personal` | `calendar.readonly` | `agent-hub-collect-calendar` |
| Business Gmail | `uv run python scripts/board_connect_google.py gmail business` | `gmail.readonly` | `agent-hub-collect-gmail-business` |
| Google Drive | `uv run python scripts/board_connect_google.py drive personal` | `drive.readonly` | `agent-hub-collect-drive` |

**Switch on:** Board > Settings (`/dashboard/board/settings`), Connect. It shows the command while the sign-in is missing, and connects by itself afterwards.
**Proof:** `sqlite3 -readonly "$DB" "SELECT s.id, s.state, c.last_ok, c.alarm FROM sources s LEFT JOIN collectors c ON c.name=s.collector"` shows `on`, a `last_ok` of the last minutes (UTC) and `0` for each connected source.
**Off again:** Disconnect in Settings: reading stops at once, and it offers to delete what was stored. The token stays in the Keychain; to end it, remove the app at myaccount.google.com/permissions and `security delete-generic-password -s <item>`.

## D: the sorter
Not handed in yet.

## E: iMessage
No migration. macOS gives **Full Disk Access per program**, and the hub runs on a Python that every script on the Mac shares, so the
hub gets none and never opens Messages. A small program of its own does: `integrations/messages-reader/reader.c`, the **Messages
reader**. It reads Apple's database (read only) and answers the hub over a socket only your user can open. The hub asks every 30 s.
Messages has to be signed in on the Mini.

**What the permission covers.** Full Disk Access is given to exactly one file, the reader. Nothing else on the Mac gets it: not
Python, not `uv`, not Terminal.

**What it does not cover.** The reader answers every program that runs **as you**, and the hub tells it which chats are ticked
through a file that every such program can write. So other software running under your account cannot use Full Disk Access, but
it could ask the reader for the list of chats (names, numbers, dates) and, by writing that file, for the messages of any chat.
It can get nothing else through the reader: no other file, nothing written.

| Setting | Default | Meaning |
|---|---|---|
| `HUB_MESSAGES_READER` | `~/Library/Application Support/agent-infra/messages-reader` | the reader's folder; leave it |
| `HUB_SORTER` (hub_state `sorter_mode`) | `off` | as in C: messages are read for sorting only while this is not `off` and an account is chosen |

**Once, on the Mini, in the deploy checkout** (no deploy script does any of this):
1. Build: `integrations/messages-reader/build.sh`. It installs `~/Library/Application Support/agent-infra/bin/messages-reader`.
2. Start: `integrations/launchd/install-messages-reader.sh --load` (LaunchAgent `com.agent-infra.messages-reader`).
3. **Ayman:** System Settings > Privacy & Security > Full Disk Access: press +, then Command-Shift-G, paste
   `~/Library/Application Support/agent-infra/bin/messages-reader`, add it, switch it on. Add nothing else.
4. Restart it: `launchctl kickstart -k gui/$(id -u)/com.agent-infra.messages-reader`
5. Proof: `uv run python scripts/board_check_messages.py --hub-db "$DB"`. A good answer (numbers, dates and code words only):
```
The hub's own answer (from hub.db):
  source: on; chats ticked: 2
  last time the hub asked for Messages: 2027-01-05 10:04 Chicago -> it could read it
  last complete pass: 2027-01-05 10:04 Chicago; alarm: no
The Messages reader:
  answers: yes; version 2
  may read Messages: yes
  chats: 41; newest message: 2027-01-05 09:58 Chicago
  its list of allowed chats: 2
  newest 12 messages of the ticked chats since they were ticked: 3 with plain text, 9 read from attributedBody, 0 only an attachment, 0 not readable
```
Before anything is ticked and connected it ends with `no chat is ticked and connected: no message was read`; what matters then is
`may read Messages: yes`. The script needs no permission of its own, so it works over ssh. Many `not readable` would mean the text
parser does not fit this macOS. While sorting is off no pass runs: then "the hub asked" is from the last Choose chats.

**Not proven on a Mac.** Whether macOS counts the access for this program alone when launchd starts it has not been tried: the lead
tests that first. So have the build, the ad-hoc signature with the hardened runtime, and the reader against a real `chat.db`. If
step 5 says `may read Messages: no` after steps 3 and 4, stop and tell the lead: do not give the access to Python, `uv` or a shell.

**When to build again.** Only when `reader.c` changed: the hub and the proof then say the reader is older than expected.
`integrations/messages-reader/build.sh --replace`, then **give Full Disk Access again** (remove the old entry with -, add the file as
in step 3) and restart it (step 4). macOS ties the permission to the exact binary; without `--replace` the script refuses to
overwrite it. A macOS update can also ask for it again.

**Switch on:** Board > Settings, iMessage group chats: Choose chats, tick them, press Connect.
**Off again:** Disconnect in Settings (or untick the last chat): the reader's list is emptied and reading stops at once; Delete stored
removes the ticks and what waited. **Remove:** `integrations/launchd/install-messages-reader.sh --uninstall`, delete
`~/Library/Application Support/agent-infra/bin/messages-reader`, and remove it from the Full Disk Access list.

## F: the trial
Not handed in yet.
