"""hub_node: the per-machine daemon that carries out LOCAL wake actions for the hub (docs/20 §8).

It holds one authenticated WebSocket to the hub as the machine's launcher agent and executes
exactly two actions the hub can ask for:

  resume  claude -p '<actions.PROMPT: check the inbox, mentions_only=true first>' --resume <session-uuid> --mcp-config <file>
          --allowedTools 'mcp__hub__*'    (with the session's own CLAUDE_CONFIG_DIR: ADR 0009)
  tmux    '<actions.TMUX_TEXT>' pasted into <pane> and submitted by hub_teams.typeonce (look, then one guarded command)

Nothing else is ever run. Both are built as argv lists (no shell), every target is validated
against a strict pattern, the prompt text is a constant in this package (a wake carries no message
content: ADR 0008), and the child gets a minimal environment (never the node's own token).

Flags checked 2026-11-22 against `claude --help` (Claude Code 2.1.330: `-p/--print`,
`--resume <session-id>`, `--mcp-config <configs...>`, `--allowedTools <tools...>`) and tmux 3.8
(`set-buffer`, `if-shell -F`, `man tmux`). Channels are a research preview and are not used here.
"""
