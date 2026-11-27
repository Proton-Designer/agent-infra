# Rules: how they are enforced

Rules are edited in the console (Rules) or under `/v1/rules` (owner only). The hub resolves them per agent.

## A rule binds the agent, not a membership
Resolution is per agent. An agent in two teams is under the rules of both: if one team forbids subagents, that agent has none in
either team. This is intended.

## What enforces what
- **Claude Code sessions** (plugin hook; provisioned team members get the same commands in their settings): the rule block at every
  new context (start, clear, resume, compaction), only the change at the next prompt, and refusal of `Agent`, `Task` and `Workflow`
  (`no_subagents`) and of pushes to main or destructive git (`no_push_main`, `no_destructive_git`) when the catalog says `tools`.
  The git check reads the ordinary ways of running git. It is a guard rail, not a sandbox.
- **Hub down:** a session keeps its last answer. A new context gets the best block there is, labelled when it is not the hub's
  answer now. A session that never got one gets only what provably covers it:
  - **any session** (also one with no hub identity): the locked rules of the Default ruleset set for everyone or for the platform,
    with no condition (`locked-rules.json` in the hook state folder; replaced at every answer, kept at most 14 days);
  - **a session known to be an agent** (a provisioned team member, a fixed identity): that agent's own last copy, with its team,
    role and agent rules.
  A team's lock therefore never reaches an unrelated session. A plain session with no identity is not held to a team rule while the
  hub is down.
- **Team launch settings** deny `Agent` and `Workflow` for a member the rules forbid subagents outside any mode. A mode is enforced by
  the hook only, for as long as it lasts.
- `HUB_RULES_HOOK=0` turns the session hook off.

## The task board (`pipeline_hygiene`)
- A commit on `main` moves the cards it names to review; `scripts/prod.sh deploy` completes the cards named in the deployed range.
- A card is named by its hub id, or by a `TASK-NNN` that its title **starts** with. By number, only a started card of the team whose
  home folder is the repository moves. A backlog card moves only when named by id. A blocked card never moves.
- A card in progress with no update for 2 hours, whose assignee is active, gets one reminder and one violation.

## Once, after the first deploy
- `scripts/install-git-hooks.sh` in the main checkout (`--uninstall` removes them).
- Update the Claude Code plugin so sessions load the new hooks.
