# A chat asks for a name of its own (CHAT-NAMES, item 32)

Every chat of one vendor account speaks through the same connector. Without a name it is "an unnamed chat": its mail lies in an
inbox every such chat reads. Now it can ask for a name, and you say yes with one tap.

## What happens
1. The chat calls `whoami` and is told how to ask.
2. It calls `register_self(name="legion", purpose="sets up the laptop")`. An app with an old list of our tools does not know
   `name`: then `register_self(purpose="legion: sets up the laptop")`.
3. Console > Agents > Chat personas shows the request, with the purpose marked as written by the chat. **Yes, for now**,
   **Yes, keep** or **No**.
4. After a yes the chat passes `persona: "legion"` on every call. The hub told it so when it asked; nothing is pasted by hand.

## Rules
- A request gives nothing. A name that waits, was refused or has ended cannot read, send or be read as.
- A name never has more rights than its connector and never your trust. Only you answer (console, or `POST
  /v1/personas/requests/{id}` with your token).
- "For now" ends after 7 days without a call; the hub revokes it and a sender is told nobody will read it. The same name from the
  same connector comes back by a new request and one tap, as the same agent. Messages it had not read stay where they were
  sent, and each sender is told once "gone, not read": they are never put into the connector's shared inbox.
- Giving a name an address of its own (`/a/<name>/mcp`) is "keep": its end date goes.
- One connector asks for at most 6 names a day. A request for a name used here before says so ("used before, until ...").
- `self` never brings back a name you took away yourself: that one waits for your tap.
- At most 3 requests of one connector wait; an unanswered one lapses after 7 days; a No holds for a day.
- The hub cannot tell the chats of one account apart. A name is a label, not a wall: another chat of the account that learns it
  can pass it.
- A connector signed in at an agent's own address (`/a/<name>/mcp`) is that one agent's: `register_self` works as before.

## The start sheet
`whoami` (and `briefing`) answer with `about_me` and `start`: what waits, whether this identity may read the Brain, what a sender
is told about reaching it, when a "for now" name ends, and the next step. A Claude Code session outside a team gets the same at
its start (plugin 0.2.26; `GET /v1/agents/me/start-brief`). Team members get theirs from their team.

## Recognised without passing a name (CHAT-TIES)
ChatGPT (`openai/session`) and the Claude app (`com.anthropic/session`) send a session field with every call. The hub keeps
only a SHA-256 of (connector id + value), never the value. `HUB_CHAT_TIES`, per app:
- `watch` (the default for both): noted, nobody's answer changes.
- `on`: a call that passes no name, whose id was seen with exactly one living name of that connector, is made as that name:
  same rights, same label, never your trust. `whoami` says "recognised by this conversation" (a passed name: "named by you")
  and a passed name always wins. After your yes to `register_self`, that chat passes nothing.
- `off`: nothing noted, nothing recognised.

An id seen with two names recognises nobody, for good. Others are forgotten after 30 days unseen. An ended, revoked or moved
name is not recognised. A name taken away, or given again, forgets the chats that had it: the next chat to get it is not the
earlier one. While the clock guard holds (the machine's clock jumped), nothing goes by its age and an old id recognises
nobody. After `hub agent set-id` of a connector its ids start over.

**Before you switch an app `on`.** Nothing says what Claude's field stands for: if it were one per account, every chat of the
account would be recognised as the first named one and read its mail. Read the counts (read only):
in the deploy folder, `.venv/bin/python -m hub.agents.chat_ties "$HOME/Library/Application Support/agent-infra/hub/hub.db"`
Switch an app on only when, for that app: two names of one connection, both used in that app on the same device (two devices
prove nothing), were seen with different ids, no id was seen with two names, and one id was seen again an hour or more later.

## Settings (`prod.env`)
- `HUB_CHAT_KEYS=1`: named chats at all.
- `HUB_CHAT_NAMES=ask` (default): as above. `off`: a chat cannot ask; `register_self` from an unnamed chat writes nothing.
  `self`: a name is given without a tap. Do not set `self` without deciding that chats may name themselves.
- `HUB_CHAT_TIES=chatgpt=watch,claude_app=watch` (default): as above. A value that is not `off`, `watch` or `on` is `off`.

## Field notes (does an app say which chat is calling?)
For 7 days from the first call the hub counts, per connector kind, which `_meta` keys and header names arrive. Never a value.
Then it stops by itself and the record stays. `off` also stops it. Read it (read only):
`sqlite3 "file:$HOME/Library/Application%20Support/agent-infra/hub/hub.db?mode=ro" "SELECT value FROM hub_state WHERE key='chat_fields'"`
