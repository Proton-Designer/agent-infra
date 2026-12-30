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
Migration `081_board_projects.sql`: a project is a row of `goals`; the new tables hold only what goals lack. No program, no sign-in, no file permission, no setting of its own.

**Switch on:** `board_mode` = `shadow` (section A): the new Home is at `/dashboard/home-next` beside the present one. `on`: it is `/dashboard`.
**Proof:** open `/dashboard/home-next`: its "Needs you" count is the present card's rows plus one "Assign" row for each open project without an owner.
**Off again:** `board_mode` = `off`: the present Home is back at once. Projects made meanwhile stay as goals and show under Work.

Good to know:
- "New task" shows only once `/dashboard/work/tasks/new` exists (the lead's engineers build it); then it needs no change here.
- An item of a project goes to that project's owners through hub/owners, so an owner is asked only while `HUB_OWNERS` is on. With it off or in shadow, a new message in a project is listed there and wakes nobody.
- `ask_owner` takes optional `points`, `effects`, `otherwise`, `look`, `steps`, `links` and `kind`. A question without them still opens. The agents' instructions do not mention them yet.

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
Migration `083_board_sorter.sql`. No LaunchAgent: the hub starts one short `claude -p --model haiku` session at a time and only while something waits. It needs parts A, B and C (this branch contains them).

| Setting | Default | Meaning |
|---|---|---|
| `HUB_SORTER` (hub_state `sorter_mode`) | `off` | `off`; `shadow` = the trial: it writes down what it would do; `on` = it also makes projects and alerts by category |
| `HUB_SORTER_ACCOUNTS` | empty | comma list of Claude config folders it may use. Ayman chooses one in Board > Settings (hub_state `sorter_account`); none chosen = nothing is read or sorted. The default folder `~/.claude` may be listed: the hub then leaves `CLAUDE_CONFIG_DIR` out, as claude needs |
| `HUB_SORTER_CLAUDE` | `claude` | the Claude Code CLI; give the absolute path (here `/Users/aymanmohammed/.local/bin/claude`), a LaunchAgent's `PATH` is short |

**Sign-in:** none of its own. The chosen config folder must be signed in to a Claude plan already, for the macOS user the hub runs as. An API key is never used and never passed on.
**Limits:** one conversation per session, about 2,300 tokens in, 180 to 500 out, and 3 to 4 s (measured on the Mini); 120 s at most, then it is killed; none while the Mini is short of memory.
**Alerts:** only while it is `on`. A category that applies does what Board > Owners says: a push also at night, a push after the quiet hours, or a line of the digest. At most 6 pushes in 24 h from the categories that also ring at night, and at most 6 from the others together; the rest go to the digest. A mail the present rules already told of is not told again.
**What it costs:** `sqlite3 -readonly "$DB" "SELECT substr(started_at,1,10), count(*), sum(tokens_in), sum(tokens_out), round(sum(seconds)) FROM sort_batches GROUP BY 1"`: sessions, tokens and seconds per day (UTC days).
**Switch on:** set the two settings, restart the hub, `board_mode` = `shadow`, then in Board > Settings choose the account and set Sorting to the trial.
**Proof:** `sqlite3 -readonly "$DB" "SELECT state, result_code, count(*) FROM sort_batches GROUP BY 1,2"` shows `done|ok|<n>`. A row `failed` with `signed_out` or `limit` says what is wrong. Look once for the text of a sorted mail under the chosen config folder: there must be none.
**Off again:** `sorter_mode` = `off`. The present collectors go on as before. "Delete stored" in Settings takes the results of a source too.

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
No migration, no program, no sign-in, no setting of its own. The page is the Trial tab, `/dashboard/board/trial` (there while `board_mode` is not `off`).

**Switch on:** as in section D: `board_mode` = `shadow`, choose the account in Board > Settings and set Sorting to Trial (`sorter_mode` = `shadow`). The trial makes no project, asks nobody and wakes nobody.
**Proof:** `sqlite3 -readonly "$DB" "SELECT verdict, count(*), count(mark), sum(mark='right'), sum(landed) FROM sort_results GROUP BY 1"`: results per verdict, how many are marked and right; the last column stays `0` during the trial.
**How long:** until each domain that matters has 20 marked results (under that, or under 90% right, switching it on asks once and says the numbers). A week is a sensible start. Results go after the "Keep for" days, marks with them.
**Switch per domain:** in the table, "Give tasks to its owner by itself" (`domains.auto`). On: a new project from a task it is sure of, in one domain, goes to that domain's owner. Off (the default): it waits under Needs you. A part has its own switch and does not follow its domain's. A task for a project that already has an owner goes to that owner either way. It acts once Sorting is `on`.
**After the trial:** Sorting = On. The tab stays, to check and mark what it did.
**Off again:** a domain's switch off; or Sorting = Off (`sorter_mode` = `off`). Marks and corrections stay. A correction is the one-line summary and the domain he chose; "Not worth showing" is kept only as the mark "wrong".
