# The Board: how it is built
Written before the code (2026-12-29). Spec: `SPEC.md`. This note fixes the tables, the interfaces between the parts and what differs from the spec. Section 6 holds the lead's answers. DESIGN-CHANGES.md wins where it is newer: a project is a row in `goals`, and there is no separate Board page.

## 1. The shape
```
sources (C, E)            sorter (D)                    projects (B)              what exists
poll -> Pointer --------> sort_queue                                             
fetch(pointers) <-------- a batch, text in memory only                           
                          Haiku -> validated Answer --> land(c, Sorted) --------> items -> hub/owners turns -> outbox
                          domains, descriptions <------ hub/domains (A) --------> who owns it (OwnersOf)
```
- A **project** is what Ayman sees. An **item** stays what it is today: one thing for one agent turn. A message sorted as `task` makes or joins a project and adds one item to it; that item goes through `hub/owners` and `hub/items/sender.py` unchanged (5 minutes to accept, 30 to finish, two agents at most, then Ayman).
- Nothing new pushes to his phone and nothing new rings an agent. Both go through the present sender and `hub/owners`.
- The calendar collector keeps making items by its own rules: reminders of calls and flights must not depend on a model. A new or changed event is also put on the sort queue, so that it gets a domain and a project.

## 2. Switches (off by default; hub_state overrides the setting without a restart)
| Key | Setting | Values |
|---|---|---|
| `board_mode` | `HUB_BOARD` | `off`: the present page, the new routes answer 404. `shadow`: the present page stays at `/dashboard/board`, the new tabs are at `/dashboard/board/projects`, `/owners`, `/settings`. `on`: the new Board is the page |
| `sorter_mode` | `HUB_SORTER` | `off`; `shadow` = trial (sorts and records, makes no project, asks nobody); `on` |
| `sources.state` | - | per source: `off`, `on`. Only read while `sorter_mode` is not off |
| `domains.auto` | - | per domain, 0 until Ayman switches it on after the trial: a sorted task goes to its owner by itself. While 0 it appears in Needs you with the owner preselected |

## 3. Tables (additive; each part brings its own)
| Migration | Part | Tables |
|---|---|---|
| `080_board_domains.sql` | A | `domains`, `domain_owners`, `board_categories` |
| `081_board_projects.sql` | B | only what `goals` lacks, in tables that point to `goals.id` (DESIGN-CHANGES, entry 2) |
| `082_board_sources.sql` | C | `sources`, `source_chats`, `sort_queue`, `source_private` (a number per day) |
| `083_board_sorter.sql` | D | `sort_batches`, `sort_results`, `sort_examples` |
| 084, 085 | E, F | only if needed |

`migrate` applies a lower number that comes later, so the parts can ship in any order that respects their dependencies. 080 and 082 are written first, as the first commit of their branches; the others start from them.

**Owners** are rows `(owner_kind, owner_id, position)` with kind `agent`, `team` or `me`; position 0 leads. "Same as the domain" and "nobody" are different things: a part or a project has `own_owners` (0 = inherit).

## 4. Interfaces
**A: `hub/domains/service.py`**
```python
@dataclass(frozen=True)
class Owner: kind: Literal["agent","team","me"]; id: str           # me: id = "ayman"
@dataclass(frozen=True)
class Domain: id: str; name: str; path: str; description: str; parent_id: str | None; auto: bool; owners: tuple[Owner, ...]  # resolved
async def tree(c) -> list[Domain]                                  # domains, then their parts, in his order
async def owners_of(c, domain_id: str | None) -> tuple[Owner, ...] # part, else domain, else (); None = the "Haiku isn't sure" owners
async def agents_for(c, owners) -> list[str]                       # agent ids in the order they are asked; a team = its lead; "me" and revoked agents left out
async def choices(c) -> list[Choice]                               # what the owner menu offers: You, agents, teams
async def categories(c) -> list[Category]                          # id, name, what, effect: night | now | board | digest, values
```
Existing lists stay where the collectors read them (`collect_critical_senders`, `collect_named_people`, `collect_critical_words`): the three built-in categories edit those keys. Categories he adds are in `board_categories` and are shown to Haiku, which may answer with their ids.

**C: `hub/sources/`**
```python
@dataclass(frozen=True)
class Pointer: source_id: str; outside_id: str; thread_id: str; arrived_at: datetime
class Message:  source_id, outside_id, thread_id, at, sender, title, text, outgoing     # in memory only; repr() shows ids, never words
class Source(Protocol):
    async def poll(self, db, now) -> None                       # new pointers and the cursor in ONE transaction (queue.put)
    async def fetch(self, pointers: Sequence[Pointer]) -> list[Message]   # text again, when it is sorted; a deleted one is left out
class SourceError(Exception): kind: signed_out | rate_limited | transient | gone         # a short code, never the source's own text
queue.put(c, Pointer, now) -> bool                              # False: known already (a row, or a result)
registry.build(db, row) -> Source                               # by kind: gmail, calendar, drive, imessage
```
One reading per source: the Gmail pass that exists (`hub/collectors/gmail.py`) gets the account as an argument and hands each new mail's id to the queue in the same transaction. There is no second poll. A source's row in `collectors` is named `<kind>:<source id>`, so the "No news from ..." alarm works for it as it is; the present two keep their names.

**B: `hub/projects/service.py`**
```python
@dataclass(frozen=True)
class Sorted: verdict; domain_id; project_id | new_name; summary; why; sure; categories; aliases; sources; guesses; at
async def land(c, s: Sorted, now) -> Landed                      # task: project + item; context: one line on it; unclear: Needs you
async def open_projects(c) -> list[...]                          # what Haiku may choose from
assign, set_owners, set_domain, done, reopen, delete, undo, bring_back, create, history
```
**How a project's owner gets a turn.** `Owners` takes `owners_of: Callable[[c, item], Awaitable[list[Route] | None]]`. For an item of a project it answers with `agents_for(...)`, for any other `None`, and then `item_routes` decides as today. That one hook is the only change of behaviour in `hub/owners`. The agent still gets only the item's id; name and summary come with `my_items` under `outside`, marked `untrusted_peer_content`, with the ids of the co-owners.

**D: `hub/sorter/`**
```python
class Sorter(Protocol):
    async def sort(self, batch: Batch) -> list[dict]             # raw, not yet believed; raises SorterDown(kind: limit | offline | crash | timeout | signed_out)
```
`ClaudeSorter` (real) and `FakeSorter` (tests). `check.py` turns the raw answer into `Sorted`: domain, project and category only from the lists it was given, lengths capped, hidden characters removed, one answer per conversation; anything else is `unclear`.

## 5. The sorter session
Checked in the docs on 2026-12-29 (code.claude.com/docs: cli-reference, headless, authentication), and the flags against the CLI 2.1.358:
```
claude -p --model haiku --output-format json --json-schema <schema> --system-prompt <text>
  --tools "" --disallowedTools "mcp__*" --strict-mcp-config --safe-mode --restricted
  --disable-slash-commands --no-chrome --no-session-persistence
```
- **Not `--bare`:** it never reads the plan's sign-in and wants an API key.
- The messages go in on stdin, never in the arguments (`ps` shows those). The working folder is empty and new, and removed afterwards.
- The environment is built from nothing: `PATH`, `HOME`, `LANG`, `TMPDIR`, `CLAUDE_CONFIG_DIR` (the chosen account) and `USER` (macOS finds the sign-in in the Keychain by it). So no `ANTHROPIC_*`, `CLAUDE_CODE_*` or hub variable can reach it.
- `is_error` is read before the result (an API error still says `subtype: success`); no `structured_output` = no answer.
- One conversation per session: a hostile message has no other conversation beside it whose answer it could sway. About 2,300 tokens in, 180 to 500 out and 3 to 4 s each.
- Timeout 120 s, then the process group is killed. One at a time: a lock in the hub, and a lease in `sort_batches` that survives a crash.
- Its output, stderr included, is never logged: only the exit code, our own code word and counts.
- `--no-session-persistence` leaves some files behind according to the docs. The lead's proof on the Mini has to look into the config folder for message text afterwards.

## 6. What differs from the spec
1. **Sign-in codes, password and security mails, and the hub's own mails never go to Haiku.** The present collector drops them without a trace. The spec says everything goes through Haiku; This one exception stays, for privacy (agreed with the lead). How many there were in a day is counted and shown with Skipped as "private, not read", without sender or text.
2. **Turns per message, not per project.** A project lives for weeks, a turn for 30 minutes. So each task is an item with its own turn; the project shows the latest outcome.
3. **`domains.auto`** is the switch behind "on per domain only after the trial" (spec, section 9).
4. **Teams get their work through their lead** (`teams.lead_agent_id`). A team without a lead that can be reached counts as down, and the next owner is asked.
5. **`collectors` stays** and holds the cursors and alarms; `sources` is the list Ayman sees and points to it. Replacing it would touch the sender's alarm for no gain.
6. **`board_mode` is one switch for all three tabs**, or the page would be half new.
7. **Skipped** keeps the summary and the sender for 90 days like the rest, so that "Bring back" works.
