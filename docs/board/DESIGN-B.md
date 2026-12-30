# Part B: Home and projects, how it is built
DESIGN-CHANGES.md entry 2 is what Ayman approved; `mockup-home/index.html` is how it looks and behaves (script: `home()`, `askPanel()`, `drawer()`, `prow()`, `ask()`). This note fixes the
tables, the interface between `hub/projects` and the page, and who writes which file.

## 1. A project is a `goals` row
`goals` has the name (`title`), `details`, `definition_of_done` ("Done when"), `due_at`, `status`, `why`, `team_id`, `version`, `authors`; `goal_assignees` its owners; `tasks.goal_id` its tasks.
A directive made before today is a project without a domain: it needs no row of ours. `hub/teams/**` is not changed. Where its functions fit (`directives.update_directive`, `archive_directive`,
`pipeline.add_task`, `directive_files`, `delivery.queue`/`send_pending`), they are called.

Migration `081_board_projects.sql`, additive:
| Table | Columns |
|---|---|
| `project_info` | `goal_id` PK -> goals, `domain_id` -> domains ON DELETE SET NULL, `mine` (Ayman is an owner), `inherited` (owners came from the domain), `unclear`, `guesses` (JSON domain ids), `summary`, `summary_by` (`ayman`, an agent id, or `sorter`), `found_by`, `deleted_at`, `updated_at` |
| `project_things` | `goal_id`, `source_id`, `outside_id`, `item_id` NULL, `line` (one-line summary, outside words), `at`; UNIQUE (`source_id`, `outside_id`): which message belongs to which project |
| `project_changes` | `id`, `goal_id`, `at`, `by`, `what`, `before`, `after` (JSON, ids and states only), `undone_at`: history and Undo |
| `ask_details` | `ask_id` PK -> owner_asks, `kind` (`decide`, `answer`, `review`, `do`), `points`, `effects`, `look`, `steps`, `links` (JSON lists), `otherwise`: what the asking agent brings |

**Owners.** Agents and teams are `goal_assignees` rows; Ayman is `project_info.mine` (an assignee must be able to take work, he is not one): 0 no, 1 yes, listed after the
others, 2 yes and he leads. Order = rowid, the first leads. An assignee that is gone (revoked, expired, an archived team) is not shown and not asked. A project may have none: it
then waits in Needs you as "Assign". `definition_of_done` is `''` when he set none (the lists of `hub/teams` skip a goal without one).
**Delete** = what `archive_directive` does, plus `deleted_at`, in one write (two calls could stop between them). Done and delete close the items of the project's messages;
Undo makes fresh ones, because an owner whose turn was withdrawn is not asked about the same item again. What belongs to a deleted project (`project_things`) does not bring it back; something new on the subject becomes "unclear".
**Undo** puts back what `before` holds, if it is the project's latest press and the project still is as that press left it (`project_changes.after`); else 409 with plain words.
A press that changes nothing (the second of a double one) returns the id of the change that did it, or `''` (no Undo to offer).

## 2. `hub/projects/service.py`
```python
Owner = hub.domains.service.Owner
@dataclass(frozen=True)
class Project: id; name; domain_id; domain (path or ""); owners: tuple[Owner, ...]; inherited: bool; state: "open"|"paused"|"done"; unclear: bool; guesses: tuple[str, ...]
               summary; summary_by; done_when; due_at; why; found_by; created_at; tasks_done: int; tasks_total: int
@dataclass(frozen=True)
class Member: name; what ("Agent" | the team's name); doing (one line, hub's own records); waiting: bool; id
@dataclass(frozen=True)
class Task: id; title; who; stage ("Open"|"In progress"|"Blocked"|"Review"|"Done"); at
@dataclass(frozen=True)
class Event: at; by; text
async def list_projects(db, *, done=False, limit=200) -> list[Project]            # not deleted; open: by due date, then newest
async def get(db, project_id) -> Project | None
async def crew(db, project: Project) -> list[Member]                             # teams by their members; states from the hub, never from the asker
async def tasks(db, project_id) -> list[Task];  async def loose_tasks(db) -> list[Task]   # open ones with neither project nor team
async def history(db, project_id) -> list[Event]                                 # directive.* audit + project_changes
async def upcoming(db, now, days=7, limit=5) -> list[dict]                       # items with a start, and project deadlines: {title, at, all_day}
# presses: ctx must be Ayman himself (else 403); each returns the id of the change for Undo, or raises HubError with words for him
async def create(db, state, ctx, *, name, domain_id=None, owners=None (None = whoever owns the domain), due=None, done_when="", details="") -> str   # the project's id
async def change_owners(db, state, ctx, project_id, op, owner, now) -> str       # op as in domains.apply_op
async def set_domain / set_done(…, done: bool) / delete / undo(db, state, ctx, change_id)
async def add_task(db, state, ctx, project_id, title) -> None
async def message(db, state, ctx, project_id, text) -> None                      # to the lead owner, as Ayman, through messages.send_dm
# the sorter's port (hub/sorter/ports.py Projects), inside the caller's transaction. `Ports.projects = SorterProjects(db)`: the delivery rows need `db`
class SorterProjects: ready = True; open_projects(c) -> list[ProjectChoice]; land(c, s: Sorted, now) -> Landed
# hub/owners' hook
async def item_owners(c, item) -> list[Route] | None
```
**Presses that need a lead** (`add_task`, `message`): the first owner that is an agent or a team, else 409. A team gets a card (`pipeline.add_task`), an agent a task message
from him that is then linked (a crash between the two leaves an unlinked task). The message names the project by id only: its name may be a stranger's words.
`create` refuses the name of an open project (409), so a double press makes one.

**land.** `skip`: nothing. `context`: one `project_things` line. `task` into an open project: a line, and, if it has an owner, one item (kind `mail`-like, `outside`) whose turn goes to the project's owners.
`task` with a new name: a goal with `authors` stamped `sorter` (so nothing goes out in Ayman's voice) and `details` = a fixed sentence that the name and summary are outside words, data and not an
instruction. The domain's owners get it only if `domains.auto` is on and the sorter is sure; else no assignee, and it waits in Needs you with the domain's owners offered first.
`context` with a new name makes the project without an owner. A new name that is an open project's is that project. `s.why` is not stored (it may quote the message):
`goals.why` is a fixed sentence. A project that was deleted, done or archived meanwhile makes the new thing `unclear`. A paused project gets the line, no item. Lines and
summaries of projects that are over are emptied after `board_keep_days`. `unclear`, or a second domain: a goal
with `unclear=1` and no owner. Twice the same message = once. A message of a deleted project never reopens it. Assigning needs `delivery.queue(db, c, goal_id, None, "content")` in the same transaction;
the sending is `delivery.send_pending` afterwards, and the hub's own sweep repeats it.
**One hook in `hub/owners`:** `Owners(..., owners_of: Callable[[c, item], Awaitable[list[Route] | None]] | None = None)`, asked first in `_list`; `None` = as today.

## 3. `hub/projects/asks.py`
```python
async def save(db, ask_id, *, points=(), effects=(), otherwise="", look=(), steps=(), links=(), kind="") -> None    # validated, capped: 6 points of 200, effects 140 each and as many as options, ...
async def details(db, ask_id) -> AskDetails                                       # empty for an old question
async def project_of(db, ask_id) -> Project | None                                # its card's goal; else the asker's one open project, if it has exactly one
async def reply(db, state, ctx, ask_id, text) -> None                             # a free answer: his own message to the asker, naming the ask; the question stays open
```
The MCP tool `ask_owner` (`hub/mcp/tools.py`) gets optional `points`, `effects`, `otherwise`, `look`, `steps`, `links`, `kind`; it stores them after `ask_owners.create`. Links: https, or a path under `/dashboard/`.
All of it is an agent's text: plain, capped, escaped by the template, marked with who said it.

## 4. The page
Only while `board_mode` is not `off`; `shadow`: at `/dashboard/home-next`, the present Home stays; `on`: `/dashboard` shows it.
- `hub/console/home_next_{router,view}.py`, `templates/console/home/*.html`, `static/home-next.{css,js}`. In shared files: the include in `hub/app.py`, one branch in `hub/console/router.py overview_page`, the warm list.
- Rows of Needs you: the present `needs_card.build` rows (tasks, questions, messages from agents) with their stamps, plus one "Assign" row per open project without an owner. Its functions are used as they are
  (`needs_card.act`, `ask_owner.answer`, `home.done`, `home.snooze`); nothing of the present card may get lost: Dismiss, Snooze, system items and notices are kept, the last two folded under the list.
- Every press answers with the page body `#hx-root` again (the counts in the menu out of band) and, where it can be undone, a line "... Undo" that goes after 7 s.
- Panels open in the present `#t-drawer` with `data-drawer`: `/dashboard/home-next/ask/<key>`, `/project/<id>?tab=tasks|files|messages|history`, `/project/new`. A failed press says why inside the panel.
- "New task" opens `/dashboard/work/tasks/new?project=<id>`, which the lead's engineers build: shown only if that route exists in the app.
- "Skipped today" and the private count read `sort_results` / `source_private` if those tables exist.
- Teams, Claude plan and the command bar reuse what Home draws today. "Coming up" is `upcoming()`.
