# Runbook: collectors (the hub reads Gmail and the calendar itself)

Code: `hub/collectors/`. The hub asks Google every 30 s for new mail and every 60 s for the calendar (72 h ahead; 30 days ahead every 6 h), decides by fixed rules what is an item, and writes it to the board (`hub/items/`). No model, read only, off by default. What it says to you, and when, is the sender's part (`hub/items/plan.py`).

## What it keeps
- An item: ids, title, times, place, gate, flight, status. Links are cut out of the place.
- Never: a mail's body or who sent it. Of password, code and sign-in mails, newsletters and the hub's own mails: nothing, not even that they came. (While the Board's sorter is on: how many password, code, sign-in and hub mails came that day, as one number.) Of other people's mails: only how many, one line in the digest.
- By default only header fields are asked for. Two exceptions: the calendar part of an invitation that becomes an item (its id and start), and, only with `open_matched_mail` on, the body of travel mails (flight, gate, date, time and status are kept, the text is not). With it off, a travel mail whose subject does not say it all is "Travel mail, tap to read".

## Sign in once (needs Ayman; two sign-ins, one per scope)
You need the Desktop-app client file `~/.config/agent-infra/google-oauth-client.json` (NU-3) and, in that Google Cloud project, the **Gmail API** and the **Google Calendar API** enabled. The consent screen must be **In production**; in Testing Google ends the sign-in after 7 days.

The same sign-in as a script, also for the other sources of Board > Settings (Business Gmail, Google Drive with `drive.readonly`):
`uv run python scripts/board_connect_google.py <gmail|calendar|drive> <personal|business>`. Settings shows the exact command and
connects by itself once the token is there. The Drive API has to be enabled in the Google Cloud project too. Keychain items:
`agent-hub-collect-gmail-business`, `agent-hub-collect-drive`.

Or by hand for the two collectors: on the Mini, in the repo folder, run this, choose your own Google account in the browser, and allow the one permission it shows. Then run it again with `calendar` instead of `gmail` in the first line.

```sh
uv run python - gmail <<'PY'
import json, sys
from pathlib import Path
from google_auth_oauthlib.flow import InstalledAppFlow
from brain.auth import KeychainStore, authorized_user_info
from hub.collectors.google import SCOPES
which = sys.argv[1]
client = Path("~/.config/agent-infra/google-oauth-client.json").expanduser()
flow = InstalledAppFlow.from_client_secrets_file(str(client), scopes=[SCOPES[which]], autogenerate_code_verifier=True)
creds = flow.run_local_server(host="127.0.0.1", bind_addr="127.0.0.1", port=0, access_type="offline", prompt="consent")
info = authorized_user_info(json.loads(client.read_text()), creds.refresh_token) | {"scopes": [SCOPES[which]]}
KeychainStore(f"agent-hub-collect-{which}", "agent-hub").save(info)
print("saved", which)
PY
```

The tokens are now the Keychain items `agent-hub-collect-gmail` and `agent-hub-collect-calendar`. A token for anything but exactly `gmail.readonly` or `calendar.readonly` is refused. If macOS asks whether `security` may read the item, choose Always Allow.

Google ends a sign-in when you change your Google password (mail only), when it was not used for six months, or when you remove the app. Then the alarm below comes.

**"No news from mail (or calendar) for 10 min ... it may need a new sign-in"**: run the same command again for that one. The hub sees the new token within a minute; no restart. If the log says `transient` or `rate_limited` instead of `signed_out`, it is not the sign-in, and it goes on by itself.

To end it for good: remove the app at myaccount.google.com/permissions, then `security delete-generic-password -s agent-hub-collect-gmail` (and `-calendar`).

## Switches (hub_state, no restart)
| Key | Value |
|---|---|
| `collect_calendar_mode`, `collect_gmail_mode` | `off` (default), `shadow`, `on` |
| `items_sender_mode` | `off` (default), `shadow`, `on`: whether anything is pushed |
| `open_matched_mail` | `off` (default), `on`: may the body of a travel mail be read |
| `collect_critical_senders` | JSON list: whole addresses or whole domains, `["robin@bluekite.example", "harborair.example"]` |
| `collect_named_people` | the same, for people whose mails become items |
| `collect_critical_words` | JSON list: whole words in an event's title that make it critical, `["exam"]` |

**Put the airlines you fly with on one of the two sender lists** (`collect_named_people` is enough), with the exact domain their mails come from. Only a sender on a list may change a flight that is in your calendar. Without that, a gate change for it is "Travel mail, tap to read": anybody can write "flight AB1234 is cancelled".

**What a stranger can cause.** A flight only an unlisted sender writes of, and an invitation of an unlisted sender you have not answered, are never critical: no push in quiet hours, and all such senders together get two pushes a day; the rest are lines in the digest, after your own. So the gate change of a flight that is neither in your calendar nor from a listed airline may wait for the digest.

A domain does not cover its subdomains. A list that is not valid JSON counts as empty, and the log says so.

```sh
sqlite3 "$HOME/Library/Application Support/agent-infra/hub/hub.db" "INSERT INTO hub_state(key,value,updated_at,updated_by) VALUES ('collect_calendar_mode','shadow',strftime('%Y-%m-%dT%H:%M:%fZ','now'),'ayman') ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at"
```

Order: `items_sender_mode` = `shadow`, then both collectors `shadow`, look at the board for a few days, then both collectors `on`, then the sender `on`. A collector in `shadow` rests while the sender is `on`, because the sender could not tell its items from the others.

Switching the mail collector on, also after a pause, starts at that moment: older mail is not looked at.

## Known limits
- A flight time in a mail is taken in the zone the calendar has for that flight, or the one the mail names. With neither, it is taken in your own zone.
- A flight known from mails only is changed by the sender it is known from, or one on your lists; another's mail is "Travel mail, tap to read". A stranger with a domain of his own can still make up a flight you do not have, and be told as one, within the two a day.
- The hub believes the calendar about who sent an invitation and what you answered. Set Google Calendar to add invitations "only if the sender is known": then nobody can put a forged one there. An event you did not make yourself is marked "from calendar, unverified" on the page and for the agent that deals with it; so may be one you did make, when another watched calendar has it as an invitation, and one Google made from a mail. With more than one calendar watched, an invitation made with the id of one of your own events counts as a copy of it.
- What was critical stays so for that item: taking a sender off a list counts for new items.
- An invitation you have not answered is critical only when its organizer is on the critical list. Its title and its guests count once you say yes or maybe.
- An event Google itself made from a mail (`fromGmail`) counts as your own, and a flight in it as critical: it rests on Google's own check of who may do that.
- An event created more than 72 h ahead appears within 6 h.
- Google keeps its history at least a week as a rule, in rare cases only hours. After that, up to 10,000 mails since the last good pass are listed again; beyond that the oldest are left out, and the log says so.
- After an outage mails come in at about 200 a minute (Google allows a user 6,000 units a minute, a mail costs 20). If that takes more than 10 min, "No news from mail" comes although the sign-in is good; it ends by itself.
- A mail you take out of spam later is not seen.
- A mail from a critical sender or a named person becomes an item on the board; there is no push for it by itself.
- Focus time, out of office, working location and birthdays are not items.
