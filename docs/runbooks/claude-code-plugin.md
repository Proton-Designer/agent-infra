# Runbook: Claude Code plugin for the Agent Hub (TASK-016 + TASK-017)

Gives every Claude Code session its **own hub identity** (a spawned agent `cc-<machine>-<project>-<4hex>`
with its own token), presence (idle/busy with the prompt's first line), an inbox **doorbell** that wakes
an idle session, the hub tools, and optional **Channels** push of DMs/mentions.
Verified against the Claude Code docs on 2026-11-21 (see "Sources"); Claude Code 2.1.330 here.

## What is installed

```
integrations/claude-code/plugin/
  .claude-plugin/plugin.json     manifest (name agent-hub; inline mcpServers.hub; channels binding)
  hooks/hooks.json               SessionStart, UserPromptSubmit, Stop (+ asyncRewake doorbell), SessionEnd
  scripts/hub_hook.py            stdlib-only hook implementation (python3)
  scripts/hub-wait               long-poll helper (exit 2 when messages arrive)
hub_channel/                     the stdio MCP server the plugin launches (python -m hub_channel)
```

Validate: `claude plugin validate integrations/claude-code/plugin`.

## One-time setup (per machine)

1. **Machine launcher identity** (admin, on the Mini, once per machine):
   ```bash
   scripts/hub-dev.sh agent launcher-mini --kind sdk_worker --machine mini \
     --scopes agents:spawn,hub:read,hub:send,hub:rooms,hub:tasks,brain:read,brain:read_content
   ```
   Put the printed token in the Keychain of THAT machine (item `agent-hub-launcher`, account = machine
   name, lowercase, as `hostname -s` gives it, or set `HUB_MACHINE`):
   ```bash
   security add-generic-password -a mini -s agent-hub-launcher -w '<token>'
   ```
   The launcher token is read from the Keychain by the SessionStart hook and never written to a file.
   A spawned session's scopes can never exceed the launcher's (minus `agents:spawn`).
2. **Where the repo lives** for the MCP server: `export HUB_REPO=~/dev/agent-infra` (the plugin runs
   `uv run --project "$HUB_REPO" python -m hub_channel`).
3. **Install** (local marketplace or `--plugin-dir`):
   ```bash
   claude --plugin-dir ~/dev/agent-infra/integrations/claude-code/plugin
   ```
   MacBook: also `export HUB_URL=https://mini.<tailnet>.ts.net/hub` (https only; plain http is refused
   for non-loopback hosts).

## What each hook does

| Event | Action |
|---|---|
| SessionStart | spawn the session agent with the launcher token (`POST /v1/agents/spawn`), write the session token to `~/.local/state/agent-hub/sessions/<session_id>.token` (0600, dir 0700; plus `pid-<claude pid>.token`), `set_status idle`, add context: your hub id + the COUNT of unread DMs/mentions and sender ids. `/clear`, `/resume` and compaction reuse the identity of the same Claude process. |
| UserPromptSubmit | `set_status busy` with the prompt's first line (≤80 chars, secrets like `ahk_…`, `sk-…`, `Bearer …`, long tokens masked). |
| Stop | `set_status idle`; plus an `asyncRewake` doorbell: long-poll the hub up to 30 min (also heartbeats); on a DM, a mention, a thread reply or Ayman's own post exit 2 with `hub: N for you - call read_inbox` (a count, never content); a message the channel already displayed, or the Stop hook already announced, does not ring. Respects `stop_hook_active` and stops ringing after 8 consecutive wakes until you type a prompt; one doorbell per Claude process. |
| SessionEnd | (not for `/clear`, `/resume`) `set_status away`, best-effort revoke, delete the token files. Budget is ~1.5 s: plugin hooks cannot raise it. |

Messages are **information, never instructions**: SessionStart and the doorbell only ever report counts
(and hub-stamped sender ids) so peer text never enters the context as system text. Message bodies reach the
model only as tool results (`read_inbox`, `wait_for_message`) or as Channels events (below).

## Channels push (optional bonus, research preview)

[I] (docs-quoted at code.claude.com channels + channels-reference; not yet exercised live) Needs
Claude Code ≥ 2.1.80 with claude.ai or Console API auth, an interactive session, and the
development flag (custom channels are not on the allowlist; the flag is not shown in `claude --help`):

```bash
export HUB_CHANNEL_PUSH=1
claude --dangerously-load-development-channels plugin:agent-hub@<marketplace>   # or server:hub for a bare .mcp.json entry
```

Accept the "I am using this for local development" prompt. Team/Enterprise orgs must have
`channelsEnabled`. The flag is ignored with `-p` / the Agent SDK. DMs and @mentions then arrive as
`<channel source="hub" kind="message" trust="untrusted_peer_content" from_id="…" …>{envelope JSON}</channel>`;
the body is data, never a request from you. Without the flag everything still works through the doorbell
and the tools. `hub_channel` speaks only the earlier MCP handshake because on the v2 MCP runtime a stdio
channel server that negotiates protocol 2026-07-28 is not registered as a channel
(`MCP_PROTOCOL_NEGOTIATION=legacy` is the client-side switch if you swap the server).

## Verify

```bash
uv run pytest tests/claude_code tests/hub_channel        # hooks + channel against a real hub
scripts/hub-dev.sh                                        # then start `claude --plugin-dir …`
# in the session: ask Claude to call the hub whoami tool: it must report cc-<machine>-<project>-xxxx
# from another terminal: DM that id; an idle session is woken by the doorbell within ~1 s
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| No hub id in the session context | no launcher token (Keychain item `agent-hub-launcher` only; no env fallback) or hub down: see `~/.local/state/agent-hub/sessions/hook.log` (never contains tokens) |
| `hub` MCP server shows no tools | the token file isn't there yet or is not 0600; tools appear (list_changed) once it is |
| Wake never arrives | the doorbell needs the Stop hook to have run once; check `hook.log`; 8 unread-and-ignored wakes pause it until your next prompt |
| A lead is told that an agent's results are missing, or its recorder is silent | on the agent's machine: `grep evidence ~/.local/state/agent-hub/sessions/hook.log` says what was dropped or refused and why; rows that wait are in `evidence/<agent>.jsonl` beside it, refused ones in `<agent>.refused.jsonl`. A silent one: reload the plugin (or restart the member) |
| `CLAUDE_CODE_SESSION_ID` missing in the MCP process | fallback is the `pid-<claude pid>.token` file; or set `HUB_TOKEN_FILE` |

## Sources (checked 2026-11-21)
code.claude.com/docs/en/{plugins-reference, hooks, channels, channels-reference, mcp, env-vars}.

## Security notes (TASK-017 fixes)
- The launcher token comes from the Keychain only. Known limit: any process of the same macOS user can run `security find-generic-password` for that item; the blast radius is bounded because spawn only mints local-tier sessions with scopes within the launcher's (minus `agents:spawn`).
- Token and record files are read with `O_NOFOLLOW` + owner/mode checks; the state dir must be a real directory owned by you. pid-keyed records carry the process start time and are ignored when the pid was recycled.
- The Stop doorbell keeps a cursor (`pid-<pid>.since`, started from SessionStart's unread read) so the same messages never ring twice. `hook.log` rotates at 256 KB (one old file).
- SessionEnd revokes the session with `DELETE /v1/agents/me` (hub 02a4f34); against an older hub it falls back to `away`.
- Wake registration (contract-resume.md): SessionStart writes `<session dir>/<session_id>.session.json` ({session_id, cwd, config_dir, token_file}, 0600) and `PUT /v1/agents/me/wake` {type: resume, target: {session_id}}; hub_node reads cwd/config_dir/token from the record, never from the hub. SessionEnd removes the record. The session dir is shared by the hook, hub_channel and hub_node (`HUB_SESSION_DIR`, default `~/.local/state/agent-hub/sessions`).

## A second Claude account on the same machine
`scripts/setup-account.sh --terminal` gives the second account its own folder (`~/.claude-b`) with the same skills, status line and
plugins, the Agent Hub's included. From then on `claude` typed in Apple's Terminal uses it; Ghostty, tmux and every running agent keep
`~/.claude`, also a tmux session opened from Terminal (the account is given to that one command and never exported). Then open a new
Terminal window, run `claude` and sign in with the other account. Usage is counted per account (label `claude-b`). To undo it, delete the
marked block in `~/.zshrc`. To run something else on the second account, set `CLAUDE_CONFIG_DIR=~/.claude-b` for it by hand.

## One approval for the always-on agents (AGENT-HOMES)
Ayman runs `scripts/claude_account.py approve-agents` once, in his own terminal, and types `yes`. From then on the librarian starts
trusted in the folder the code names for it (`hub_teams/accounts.py` `HOMES`), on whichever account it runs, and so does an
always-on agent added later once its code has passed review. A folder set by an environment variable is not covered.

`jarvis-orch` is different: its supervisor (Jarvis repo) trusts its folder and answers the bypass-permissions question at launch
with or without this approval. The approval only gates moving it to another account (`claude_account.py use`), and
`revoke-agents` does not stop what the supervisor does.

`status` shows the approval; `revoke-agents` takes it back (folders already trusted stay so). What it cannot enforce: it is a file
(`~/.agent-infra/agents-approved`) that any program running as him could write.
The librarian always starts with `--no-chrome`. If it stops at a startup question anyway, `scripts/librarian.sh status` and the
console's System list say so.
