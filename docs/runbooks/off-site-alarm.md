# The off-site alarm, and whether the hub is at work

Every other watcher runs on the Mini and speaks through the hub, so none of them can tell that the Mini or the hub is gone. Here silence is the alarm: ntfy holds one message for Ayman's phone, and the hub keeps moving it away. No new account, no new topic: it is his ntfy wake.

## Two questions, two addresses (private hub only)
| Address | Says | Used by |
|---|---|---|
| `GET /healthz` | the process answers. Always 200 | a deploy, the self-test, set-up scripts |
| `GET /readyz` | the hub is at work: every background loop finished a good pass lately, the database can be written, the disk has room. 200, or 503 with the names of what is late. It reads what the loops last reported, so it answers at once even with a locked database | you, and the alarm below |

`/healthz` stays as it is on purpose: a full disk or a lock would otherwise roll back the deploy that repairs it.

`/readyz` fields: `late` (part, last good pass, allowed silence, ended), `not_heard_yet` (right after a start), `not_running` (a loop that returned: a bridge that could not set itself up; it does not make the hub unready), `late_elsewhere` (a loop whose work is asking Gmail, Slack or the Brain: they have their own notices and do not count), `off_site_alarm`.

A new background loop is started with `alive.start("plain name", longest_silence_s, loop())` and calls `alive.beat()` after a pass that ended well (`hub/alive.py`). `tests/test_alive.py` fails for one that is not.

## Switching it on (Ayman's choice: a dead hub rings at night too)
1. His wake is ntfy (`wake-http.md`).
2. `HUB_DEADMAN=on` in `prod.env`, restart the hub. Only one hub may have it on for a topic: a second one would keep the first one's alarm from ringing.
3. `curl -s http://127.0.0.1:8700/readyz`: `"off_site_alarm": "off-site alarm on: rings at 14:35 unless the hub moves it"`.
4. Try it once: turn the Mini's network off for 40 minutes.

Off, or without an ntfy wake, `/readyz` and the hub's log say `no off-site alarm: ...` and why.

## What his phone shows
| What happened | When | Text |
|---|---|---|
| The hub, the Mini, its power or its internet is gone; the Mac sleeps | after 20 to 35 minutes | No sign of life from the Agent Hub since 14:20. The Mini, its internet or the hub is down. |
| The hub runs, a part of it does not | as soon as the part is late (5 to 15 minutes for most) | The Agent Hub runs, but not all of it works. Stopped: doorbells, since about 14:20. |
| All is well again | after every part has finished a pass | All clear: the Agent Hub works again. ... |
| A deploy or a restart under 20 minutes | never | |

One alarm for one fault: until the all-clear, nothing else comes. If the hub dies while a part of it is already reported, that is the same alarm.

## Planned work
Up to 72 hours, ends by itself, also when the hub is off then: the message waits at ntfy for 35 minutes after the end.
```
curl -s -X PUT http://127.0.0.1:8700/v1/deadman/pause -H "authorization: Bearer $TOK" -H 'content-type: application/json' -d '{"hours": 8}'
```
Owner or admin token. Read the answer: `"held": true` means ntfy has it and the Mini may go off. `{"hours": 0}` ends the pause. State: `GET /v1/deadman`.

## Limits
- ntfy.sh gives one address about 250 messages a day. This uses 96, and never more than 140. With 120 used up (only on a bad day) the message is set beyond midnight UTC and `/readyz` says `no off-site alarm for now`. If something else uses them up and ntfy refuses (429), the held message is taken back before it would ring falsely, and `/readyz` says that there is no alarm meanwhile. If ntfy refuses that too, a false alarm comes once, and an all-clear when it takes messages again.
- With the database fully stuck inside the hub, the hub cannot look up his topic: then the message is not sent at once with the name, and the held one comes after 20 to 35 minutes.
- It does not see ntfy.sh itself down, his phone off, or the public address (Funnel) broken while the hub is well. A check from outside is the next step for those.
- `scripts/heartbeat.sh` (`HUB_HEARTBEAT_NTFY`, another topic) may stay set. While this alarm is armed, paused or has rung, the heartbeat leaves a dead hub to it, so he hears it once, after 20 to 35 minutes instead of 3. It still tells him itself when only the Brain is down, when the hub finds itself well and has not answered its check for 10 minutes, and when `/readyz` last said `no off-site alarm ...`. It reads `HUB_DEADMAN` from `prod.env` and asks `/readyz` once a minute. `HUB_HEARTBEAT_URL` (Healthchecks.io) goes with either.
- The heartbeat counts the hub and the Brain apart and names one after three failures of its own. Three failed checks in a row that are neither's own (they fail by turns) are said once, as "The hub and the Brain on the Mac Mini failed by turns, 3 checks in a row", and nothing more rings for that outage, except the second ring of `HUB_HEARTBEAT_AGAIN`. This holds with the off-site alarm armed too: a hub that answers in between keeps moving it on, so only the heartbeat can tell.
- A Keychain that is locked or hangs does not silence `scripts/heartbeat.sh`: on a Mac where it has worked before it checks `/readyz`, which needs no token, and rings as ever. After three such runs one sentence says that the Keychain does not answer (through the hub while that is ready); it is taken back when the token is there again.
- `HUB_HEARTBEAT_AGAIN=on` in `prod.env` (off by default; needs `HUB_HEARTBEAT_NTFY`): still down after two hours, `scripts/heartbeat.sh` rings once more, whoever rang first, and then no more. Between 23:00 and 07:00 it waits for 07:00. Also when the hub was stopped on purpose.
- The Board's own quiet push steps back when this is on. With this off it works as before, only while the Board sends and a Google sign-in is there: a dead hub then rings from the heartbeat after 3 minutes and from the Board after 25 to 45. Switch this alarm on before the Google sign-ins to have one.
