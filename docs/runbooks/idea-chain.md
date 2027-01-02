# The chain from a scratch-pad note to "done" (`HUB_IDEA_CHAIN`)

Off unless `HUB_IDEA_CHAIN=1` (restart), or hub_state `idea_chain_mode` = `on` / `off`, which wins and needs no restart.

**It acts only on cards that came from the scratch pad, from notes written after it was turned on.** Nothing old is rung.

What it turns on:

| what stands still | what the hub does, 20 minutes apart |
|---|---|
| a card nobody starts | rings its holder again; gives it to another team member who is there and rings that one; tells the owner once |
| a card handed in with nobody named to check it | rings its holder once |
| a card blocked on a stopped team or a revoked agent | tells the owner once |
| a card that waits for the owner | the second try by another agent (blocker pass), unless `blocker_pass_mode` is `off` |

A step that fails three times ends with the owner being told. A step is written down before it is taken: a restart never repeats one.

It does **not** switch the blocker pass or the blocked clock on for other cards: those keep `blocker_pass_mode` and
`HUB_BLOCKED_CLOCK`. What the pad shows (Done, Blocked on, Needs you) does not depend on the switch.

To stop it: `idea_chain_mode` = `off`.
