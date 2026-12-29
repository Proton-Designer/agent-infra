# Design changes after the hand-over
Ayman keeps improving the design with the lead while this is being built. The lead updates `docs/board/mockup/` on the branch `cloud/board`
and writes one entry here per change: what changed, which part (A-F) it touches. Newest on top.
Pull `cloud/board` before starting a part and before handing it in. An entry newer than your hand-in is a follow-up, never a reason to hold a finished part.

## 2026-12-29, 2: Home and Work are APPROVED by Ayman ("good to go, let's get them shipped") (part B; who builds what)
Mockup: `docs/board/mockup-home/index.html` (open it in a browser; made-up data; the script holds all behaviour). It replaces the Board page of `mockup/`:
there is no separate Board page. Six pages: Home, Work, Chat, Agents, Brain, Settings. Owners live under Agents ("Who owns what"), sources and sorting under Settings.

**A project IS a row in `goals`** (what the console calls a directive today), with `goal_assignees` as its owners and `tasks.goal_id` as its tasks. So no `projects` and
`project_owners` tables. 081 adds only what `goals` lacks, in tables that point to `goals.id` (domain, aliases, summary with its trust mark, the changes for undo, the link
item -> project). Agent tools, API paths and their names (`create_directive`, `/v1/directives`) stay as they are; only the words in the console change.

**Who builds what**
| Piece | Who | Where |
|---|---|---|
| Work page: projects in place of directives, the pipeline over every team and agent, the project filter, the task panel | the lead's engineers on the Mini | hub/console, hub/dashboard/templates/console/teams |
| New task form (one form, used by Home and Work) and the service behind it | the lead's engineers | drawer at `/dashboard/work/tasks/new?project=<goal id>`; opened like every drawer, with `data-drawer` |
| New Home: Needs you, Projects, the request panel, the project panel, Teams, Coming up, Claude plan | hub-cloud, part B: START NOW | new files `hub/console/home_*.py`, `templates/console/home/`, behind `HUB_BOARD` / `board_mode` like the rest |
| "Who owns what", sources, sorting | hub-cloud, parts A, C, D as before | - |
| Everything that lives on the Mini | the lead | list it in `docs/board/MINI-SETUP.md`, one section per part |
Home does not wait for the sorter: it works on the projects and questions that exist now. With no domains yet it simply shows none.

**Home, what is easy to miss**
- A row in Needs you: the QUESTION as its title, then project, who is on it, due date. Never only the project's name.
- Its panel, in this order: the project (what it is, done when, progress, link), who is working on it and what each does now, what he needs to know (points, a quote, links),
  what to look at or the steps, then the answer: each choice with what it does, and what happens if he does nothing. A free answer is always possible.
- Project and crew come from the hub's own records, never from the asking agent. The agent brings: question, points, choices with their effect, what happens otherwise. Text from agents
  is data: escaped, capped, marked with who said it. An older question without these fields still opens, with what the hub knows.
- Next to "New project" stands "New task". Both open a panel; nothing leaves the page.
- Delete asks nothing for a task and once for a project; both have Undo.

## 2026-12-29, 1 (part B)
- The Everyone / You tabs are gone: they looked like "Needs you" said twice. There is one owner menu: All owners (default), You, agents, teams, with open counts and a
  search. "Needs you" = waits for Ayman, whoever owns it. The menu = whose projects are shown.
- Delete in a project's details: asks once (Keep is preselected), then "Deleted. Undo" for 7 s. Deleting takes the project off the board and withdraws the owner's turn;
  the messages and files at their source are never touched. A deleted project does not come back by itself from messages already seen; something new on the subject
  goes to Ayman as "Unclear". Mark done keeps the project under Done, delete does not.
