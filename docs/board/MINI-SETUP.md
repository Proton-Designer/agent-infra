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
- "New task" opens the same form as the Work page (`/dashboard/work/tasks/new`).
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

**Switch on:** Settings > Sources and sorting (`/dashboard/board/settings`), Connect. It shows the command while the sign-in is missing, and connects by itself afterwards.
**Proof:** `sqlite3 -readonly "$DB" "SELECT s.id, s.state, c.last_ok, c.alarm FROM sources s LEFT JOIN collectors c ON c.name=s.collector"` shows `on`, a `last_ok` of the last minutes (UTC) and `0` for each connected source.
**Off again:** Disconnect in Settings: reading stops at once, and it offers to delete what was stored. The token stays in the Keychain; to end it, remove the app at myaccount.google.com/permissions and `security delete-generic-password -s <item>`.

## D: the sorter
Migration `083_board_sorter.sql`. No LaunchAgent: the hub starts one short `claude -p --model haiku` session at a time and only while something waits. It needs parts A, B and C (this branch contains them).

| Setting | Default | Meaning |
|---|---|---|
| `HUB_SORTER` (hub_state `sorter_mode`) | `off` | `off`; `shadow` = the trial: it writes down what it would do; `on` = it also makes projects and alerts by category |
| `HUB_SORTER_ACCOUNTS` | empty | comma list of Claude config folders it may use. Ayman chooses one in Settings > Sources and sorting (hub_state `sorter_account`); none chosen = nothing is read or sorted. The default folder `~/.claude` may be listed: the hub then leaves `CLAUDE_CONFIG_DIR` out, as claude needs |
| `HUB_SORTER_CLAUDE` | `claude` | the Claude Code CLI; give the absolute path (here `/Users/aymanmohammed/.local/bin/claude`), a LaunchAgent's `PATH` is short |

**Sign-in:** none of its own. The chosen config folder must be signed in to a Claude plan already, for the macOS user the hub runs as. An API key is never used and never passed on.
**Limits:** one conversation per session, about 2,300 tokens in, 180 to 500 out, and 3 to 4 s (measured on the Mini); 120 s at most, then it is killed; none while the Mini is short of memory.
**Alerts:** only while it is `on`. A category that applies does what the owners page (Who owns what) says: a push also at night, a push after the quiet hours, or a line of the digest. At most 6 pushes in 24 h from the categories that also ring at night, and at most 6 from the others together; the rest go to the digest. A mail the present rules already told of is not told again.
**What it costs:** `sqlite3 -readonly "$DB" "SELECT substr(started_at,1,10), count(*), sum(tokens_in), sum(tokens_out), round(sum(seconds)) FROM sort_batches GROUP BY 1"`: sessions, tokens and seconds per day (UTC days).
**Switch on:** set the two settings, restart the hub, `board_mode` = `shadow`, then in Settings > Sources and sorting choose the account and set Sorting to the trial.
**Proof:** `sqlite3 -readonly "$DB" "SELECT state, result_code, count(*) FROM sort_batches GROUP BY 1,2"` shows `done|ok|<n>`. A row `failed` with `signed_out` or `limit` says what is wrong. Look once for the text of a sorted mail under the chosen config folder: there must be none.
**Off again:** `sorter_mode` = `off`. The present collectors go on as before. "Delete stored" in Settings takes the results of a source too.

## E: iMessage
No migration. macOS gives **Full Disk Access per program**, and the hub runs on a Python that every script on the Mac shares, so the
hub gets none and never opens Messages. A small program of its own does: `integrations/messages-reader/reader.c`, the **Messages
reader**. It runs as Ayman, never as root, reads Apple's database (read only) and answers over a socket. The hub asks every 30 s.
Messages has to be signed in on the Mini.

**The lock.** The reader gives only the chats on its own list, and only messages from after a chat came onto it. The list, the
programs and the sockets are in `/Library/agent-infra-messages`, which belongs to root: no program that runs as Ayman can write
there, the hub included. A second program of root's, `chats.c` (**chats-helper**), changes the list for the console: in Settings
Ayman ticks chats, presses Save and types the **Messages password**. The hub only passes both on over a socket. The helper checks
the password itself, against a salted slow hash in a file only root can read, and writes the list. Taking a chat off needs no
password. Wrong passwords are counted in root's folder: from the third on the next try waits 30 s, twice as long each time, at most
15 minutes, and a restart changes nothing. The password is changed in the console with the old one; a forgotten one is replaced by
running the install command again.

`sudo -k /Library/agent-infra-messages/allow-chats` stays as a fallback when the helper does not work: it brings the reader's list
to what is ticked, showing the change by name and asking for a typed `yes`.

**What stays open. Ayman has to know this:**
- Every program that runs as Ayman, agents too, can read the **chats on the list**, and the **names, numbers and dates of all
  chats** (Settings needs those to offer the choice).
- **The hub runs as Ayman and sees the password as it passes**, so a program that changes the running hub, or that controls the
  browser he types it in, could catch it and add any chat. That is weaker than typing a password in Terminal; Ayman accepts a
  console password.
- A program of his can take chats off the list (it reads less then), and can use up password tries so that he has to wait.
- Any program of his can write the wish that `allow-chats` reads. So if that fallback is used, **read what it shows** before the `yes`.
- Other user accounts of the Mac could read the ids on the list (for a one-to-one chat that is the number), no message.

| Setting | Default | Meaning |
|---|---|---|
| `HUB_MESSAGES_READER` | `/Library/agent-infra-messages` | where the hub looks for the socket; leave it |
| `HUB_MESSAGES_WISH` | `~/Library/Application Support/agent-infra/messages-wish` | where the hub writes what is ticked; leave it: the command looks there alone |
| `HUB_SORTER` (hub_state `sorter_mode`) | `off` | as in C: messages are read for sorting only while this is not `off` and an account is chosen |

**Before (the lead).** In the deploy checkout, at the reviewed commit: `integrations/messages-reader/install.sh` changes nothing and
prints the install command with the SHA-256 of `install.sh`. Compare it with the reviewed commit
(`git show <commit>:integrations/messages-reader/install.sh | shasum -a 256`, on another machine if possible) and give Ayman that
command. It copies the file to a folder of root's first and stops when it is not the reviewed one; the copy checks every other file
the same way. So a file changed between the review and the password is not installed.

**Ayman, once, in Terminal on the Mini:**
1. Paste the install command from the lead and give the Mac password. It ends with "Installed (version 3)".
2. System Settings > Privacy & Security > Full Disk Access: press +, then Command-Shift-G, paste
   `/Library/agent-infra-messages/messages-reader`, add it, switch it on. Add nothing else: not Terminal, not Python.
3. `sudo launchctl kickstart -k system/com.agent-infra.messages-reader`
4. Settings > Sources and sorting, iMessage group chats: Choose chats, tick them, type the Messages password, press Save.
   Every later change is made there too.

**Where the reader is installed already** (version 3): the same install command, without `--replace`. It leaves `messages-reader`
as it is, so Full Disk Access stays, adds the helper beside it and asks for the Messages password (typed twice, not shown). Skip
steps 2 and 3. Until then the panel says one sentence and shows that command.

**Proof** (needs no permission, works over ssh): `uv run python scripts/board_check_messages.py --hub-db "$DB"`. A good answer
(numbers, dates and code words only):
```
The hub's own answer (from hub.db):
  source: on; chats ticked: 2
  last time the hub asked for Messages: 2027-01-05 10:04 Chicago -> it could read it
  last complete pass: 2027-01-05 10:04 Chicago; alarm: no
The Messages reader:
  answers: yes; version 3
  may read Messages: yes
  chats: 41; newest message: 2027-01-05 09:58 Chicago
  its list of allowed chats: 2
  newest 12 messages of the ticked chats since they were ticked: 3 with plain text, 9 read from attributedBody, 0 only an attachment, 0 not readable
```
After steps 1 to 3 it ends with `no chat is ticked, connected and allowed: no message was read`; what matters then is
`may read Messages: yes`. Many `not readable` would mean the text parser does not fit this macOS. While sorting is off no pass runs:
then "the hub asked" is from the last Choose chats.

**Not proven on a Mac (the lead tests these first):**
- the build with the hardened runtime and the ad-hoc signature, and the reader against a real `chat.db`;
- that launchd makes the socket in root's folder with Ayman as its owner and hands it to a daemon that runs as Ayman;
- that Full Disk Access counts for this program alone when launchd starts it as a system daemon with `UserName`, also after a restart
  of the Mac, and that the same program started from a shell gets none;
- that `/`, `/Library` and `/Library/LaunchDaemons` are root's and not writable by a group (the install says so if not);
- that no program without Full Disk Access can move `~/Library/Messages` or `~/Library` aside and put a made-up database there: it
  could give a chat a false name in what the command shows;
- that `allow-chats` works under `sudo` in Terminal: password each time, the wish read as Ayman, the question;
- that launchd starts `chats-helper` as root on the first connection to its socket, and that it may ask the reader for a name.
If `may read Messages` stays `no` after step 3, stop: do not give the access to Python, `uv` or a shell.

**When to install again.** Only when a file in `integrations/messages-reader` changed: the hub and the proof then say the reader is
older than expected. The install command with `--replace` in place of the last `""`; the list stays. macOS ties the permission to the
exact binary, so **Full Disk Access has to be given again** (remove the old entry with -, then steps 2 and 3). A macOS update can also
ask for it again.

**Off again:** Disconnect in Settings: the hub stops at once, the ticks and the reader's list stay. To close a chat for other
programs too, untick it and press Save (or press Delete stored for all). **Remove:** `sudo -k /Library/agent-infra-messages/uninstall`,
then take `messages-reader` off the Full Disk Access list.

## F: the trial
No migration, no program, no sign-in, no setting of its own. The page is the Trial tab, `/dashboard/board/trial` (there while `board_mode` is not `off`).

**Switch on:** as in section D: `board_mode` = `shadow`, choose the account in Settings > Sources and sorting and set Sorting to Trial (`sorter_mode` = `shadow`). The trial makes no project, asks nobody and wakes nobody.
**Proof:** `sqlite3 -readonly "$DB" "SELECT verdict, count(*), count(mark), sum(mark='right'), sum(landed) FROM sort_results GROUP BY 1"`: results per verdict, how many are marked and right; the last column stays `0` during the trial.
**How long:** until each domain that matters has 20 marked results (under that, or under 90% right, switching it on asks once and says the numbers). A week is a sensible start. Results go after the "Keep for" days, marks with them.
**Switch per domain:** in the table, "Give tasks to its owner by itself" (`domains.auto`). On: a new project from a task it is sure of, in one domain, goes to that domain's owner. Off (the default): it waits under Needs you. A part has its own switch and does not follow its domain's. A task for a project that already has an owner goes to that owner either way. It acts once Sorting is `on`.
**After the trial:** Sorting = On. The tab stays, to check and mark what it did.
**Off again:** a domain's switch off; or Sorting = Off (`sorter_mode` = `off`). Marks and corrections stay. A correction is the one-line summary and the domain he chose; "Not worth showing" is kept only as the mark "wrong".
