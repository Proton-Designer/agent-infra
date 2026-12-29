# What the Board needs on the Mini
One section per part, filled in by the part's branch. The lead does these steps; steps marked **Ayman** need Ayman. Everything is off until it is switched on here.
No part needs a new program or LaunchAgent unless its section says so. `DB` below is `$HOME/Library/Application Support/agent-infra/hub/hub.db`; the proof commands only read.

A switch in `hub_state` works without a restart and wins over the setting:
```sh
sqlite3 "$DB" "INSERT INTO hub_state(key,value,updated_at,updated_by) VALUES ('board_mode','shadow',strftime('%Y-%m-%dT%H:%M:%fZ','now'),'ayman') ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at"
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
Not handed in yet.

## D: the sorter
Not handed in yet.

## E: iMessage
Not handed in yet.

## F: the trial
Not handed in yet.
