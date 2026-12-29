# Design changes after the hand-over
Ayman keeps improving the design with the lead while this is being built. The lead updates `docs/board/mockup/` on the branch `cloud/board`
and writes one entry here per change: what changed, which part (A-F) it touches. Newest on top.
Pull `cloud/board` before starting a part and before handing it in. An entry newer than your hand-in is a follow-up, never a reason to hold a finished part.

## 2026-12-29, 1 (part B)
- The Everyone / You tabs are gone: they looked like "Needs you" said twice. There is one owner menu: All owners (default), You, agents, teams, with open counts and a
  search. "Needs you" = waits for Ayman, whoever owns it. The menu = whose projects are shown.
- Delete in a project's details: asks once (Keep is preselected), then "Deleted. Undo" for 7 s. Deleting takes the project off the board and withdraws the owner's turn;
  the messages and files at their source are never touched. A deleted project does not come back by itself from messages already seen; something new on the subject
  goes to Ayman as "Unclear". Mark done keeps the project under Done, delete does not.
