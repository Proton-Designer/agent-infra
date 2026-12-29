# Runbook: Brain + Board (facts, items, owners, collectors, taps)

What it is: the hub keeps what is true about Ayman now (**facts**), reads his calendar and mail itself (**collectors**), puts each thing on the board once (**items**), tells him through one queue (**sender**), gives what needs judgement to one agent at a time (**owners**), and lets only his own tap decide sensitive acts (**trust**). Wiring: `hub/board.py`. Page: `/dashboard/board`.

Everything is off by default. Off, the hub behaves as before: no loop does anything, `/v1/facts` and `/v1/items` answer 404, no tool list changes.

## Switches
| Part | Setting (`prod.env`, restart) | hub_state key (no restart, also on the page) |
|---|---|---|
| Facts and the Now card | `HUB_FACTS` | `facts_mode` |
| Notices, digest, reminders | `HUB_ITEMS_SENDER` (`on` also needs `HUB_ATTENTION=1`) | `items_sender_mode` |
| Owners | `HUB_OWNERS` (`on` counts only while the sender is on) | `owners_mode` |
| Mail | `HUB_COLLECT_GMAIL` | `collect_gmail_mode` |
| Calendar | `HUB_COLLECT_CALENDAR` | `collect_calendar_mode` |
| Outside marks and taps | - | `trust_mode` |

Each is `off`, `shadow` (does the work, writes it down, tells nobody) or `on`.

**The agents' tools and the Now card need the setting, not only the key.** `remember` and `read_facts` are offered when `HUB_FACTS` is not off at the start; `my_items`, `accept_item`, `claim_act`, `finish_item`, `refuse_item` and `report_item` when `HUB_OWNERS` is not off, on the hub's own machines only. So set both to `shadow` and restart once; from then on the key alone moves them between shadow and on.

## Order
1. **Backup, then deploy.** Migrations 071 to 074 only add tables.
2. **`trust_mode=shadow`, `HUB_FACTS=shadow`, `HUB_ITEMS_SENDER=shadow`, `HUB_OWNERS=shadow`,** restart. Nothing is said to anybody. A week.
3. **Ayman signs in to Google once for each** (collectors.md). Then both collectors `shadow`. Compare the board with what he really got, for a week.
4. **Ayman fills the lists on the page:** critical senders, named people (with the exact mail domains of his airlines), critical words, his ventures, who may speak for him, who is asked for which area.
5. **`trust_mode=on`, then facts `on`.** The card appears once a fact changes, or at 03:30.
6. **Collectors `on`, then the sender `on`.** A collector in shadow rests while the sender is on. Turn off whatever told him about the same calendar and mail before (stage 0 of the design), or he hears of things twice.
7. **Owners `on`** when at least one area has a list.

**Rollback:** the part's switch to `off`. What the push service still holds is withdrawn within a minute; the tables stay and hurt nothing. "stop alerts", as a line of his own on the hub or on the page, silences all but critical news at once.

## What only Ayman decides
| Choice | Default | Where |
|---|---|---|
| Titles and places in pushes (hosted ntfy.sh can read them) | off: "Moved: Wed Feb 10 3:00 PM event" | page, or `HUB_ITEMS_PUSH_TITLES` |
| The body of travel mails may be read, in memory only | off: "Travel mail, tap to read" | page, or `HUB_COLLECT_OPEN_MAIL` |
| Who may pass on his words as his | nobody: he is asked | page |
| Critical senders, named people, critical words | empty | page |
| Whether facts about Tenure are kept here | he adds the venture, or not | page |

## What he can answer
In any message of his own on the hub, on a line of its own, with the number a digest gave: `undo ABC123`, `ABC123 yes` (or `no`, a name, a date), `ABC123 got it` / `duplicate` / `wrong`, `ABC123 done`, `stop alerts`, `resume alerts`. Money, permissions, accounts and the like are never answered this way, only on the page.

## For an agent
- The Now card comes as `now_card` with `whoami` and `briefing`, and otherwise once a day and again when it changed.
- `remember` with his exact words; the hub checks them. From an agent he has not named, he is asked.
- Only agents on the hub's own machines may report items (`report_item`, `POST /v1/items/report`); others get 403.
- "from calendar, unverified" on an item: somebody else made the event, or the hub cannot tell that he did. Its organizer and Ayman's yes are the calendar's word and can be forged, so do not act on them alone.
- An offered item arrives as a line from `system`. `accept_item` within 5 minutes, `claim_act` before anything leaves the hub, `finish_item` within 30. An item goes to at most two agents, then to him; the recording of a call counts anew.

## How to see that it works
`GET /v1/facts`, `GET /v1/items/mine`, the page (it says why he hears nothing, if so), and `hub_state` `facts_shadow` for the counts in shadow. Logs: `hub.board`, `hub.items`, `hub.collectors`, `hub.facts`, `hub.trust`, `hub.mcp` (the tools and the card): ids and counts, never words. What owners do is in the item's history, not in a log.

## Known limits
- What time changes (a trip that ended, a change that begins today) is applied every 20 s, never by a read. So for up to 20 s the Now card may still name what just ended, and a fact that just began is not shown yet (what it replaces still is). The same holds for up to 20 s after facts are switched on.
- A call cancelled while the Mini is off still rings its reminders: they are at the push service already, and the hub cannot take them back. The "Mini has gone quiet" push comes about 25 to 45 minutes after the hub stops; a lost Google sign-in alone never causes it ("No news from mail" does). With `HUB_DEADMAN=on` the off-site alarm of the whole hub takes its place ([off-site-alarm.md](off-site-alarm.md)).
- Only critical reminders are handed over ahead. Others do not come while the Mini is off.
- The quiet push uses 72 of ntfy.sh's messages a day (with `HUB_DEADMAN=on` none; that alarm uses 96). The free limit is believed to be 250: check it before the sender goes on.
- An agent that rewords outside text completely is not marked. Taps and the list of speakers still stop it.
- An agent with a shell on the Mini can edit `hub.db` directly. Only hub-key-isolation.md closes that.
- A recording is matched to a call by the meeting's id, or by the call's whole title in the subject. Otherwise it is an item of its own.

## Where it differs from the design, and why
| Design | Built | Reason |
|---|---|---|
| A sender of its own to ntfy | Through `system_posts.dispatch_owner`, `attention` and `hub/delivery/wake.py` | One way to his phone, one daily budget; a second pusher fails the hub's own guard test |
| Titles in pushes | Off, his choice | ADR 0008: hosted ntfy reads them |
| A turn ends after 30 minutes | It waits while his tap is open (up to 24 h), then 30 minutes start again | Else an item changed hands while he was thinking |
| Digest in one line | One line each, with the item's number | He can answer by number |
| Entity notes and a "Now" note in the Brain | The text is made (`card.note_text`), nothing is written | Only the librarian writes notes: a later step with the lead |
| Card with a session's first reply | With `whoami`/`briefing`, and once a day per agent | The endpoint is stateless: the hub does not see where a session starts |
