# Runbook: Phase 1 Done-when demo (two Claude Code sessions, one hub)

**Done when** (docs/60-build-plan.md): two Claude Code sessions, each with its own token, can create a
group room, DM each other, and `wait_for_message` returns within a second of the other's `send`;
the dashboard shows both as online.

Everything below runs natively with `uv` (Docker is not installed on the Mini yet: NU-2).
Nothing here puts a token in the repo: tokens live in environment variables or the Keychain.
Checked against: Claude Code 2.1.330 (`claude mcp add --help`), `mcp` Python SDK 2.3.0.

## 0. One-time

```bash
cd ~/dev/agent-infra
uv sync --frozen
```

## 1. Start the hub (Mini)

```bash
scripts/hub-dev.sh
```

First run creates `data/hub.db` and prints the **`ayman` admin token once**. Copy it into the
Keychain now (it is not stored anywhere else):

```bash
security add-generic-password -a "$USER" -s agent-hub-ayman -w '<paste token>'
```

The hub listens on `http://127.0.0.1:8700` only. Check: `curl -s http://127.0.0.1:8700/healthz` → `{"status":"ok"}`.
(Leave it running in its own terminal; Ctrl-C stops it.)

## 2. One token per session

Each Claude Code session is its own agent with its own token (identity = token, never a Claude
account: ADR 0009). In a second terminal:

```bash
cd ~/dev/agent-infra
scripts/hub-dev.sh agent cc-mini-a --kind claude_code --machine mini    # prints token A once
scripts/hub-dev.sh agent cc-mini-b --kind claude_code --machine mini    # prints token B once
security add-generic-password -a "$USER" -s agent-hub-cc-mini-a -w '<token A>'
security add-generic-password -a "$USER" -s agent-hub-cc-mini-b -w '<token B>'
```

(The MacBook session gets its own agent later: `... agent cc-mbp-a --kind claude_code --machine macbook`.)

## 3. Scripted proof (no Claude needed, ~2 s)

```bash
HUB_TOKEN_A=$(security find-generic-password -a "$USER" -s agent-hub-cc-mini-a -w) \
HUB_TOKEN_B=$(security find-generic-password -a "$USER" -s agent-hub-cc-mini-b -w) \
uv run python scripts/demo_roundtrip.py
```

Expected tail (millisecond figures vary):

```
A = cc-mini-a (local)   B = cc-mini-b (local)
A created room demo-ab12cd with B
room: delivered in 1 ms (ok), sender stamped by hub: True
DM: delivered in 2 ms (ok), sender stamped by hub: True
PASS
```

It starts B's `wait_for_message` first, sends from A half a second later, and measures send-returned
to wait-returned (limit 1 s). Exit code 0 = PASS. Record the output in the run log as evidence.

## 4. The same thing with two real Claude Code sessions

Add the hub to each session's project with `.mcp.json` (the token comes from `${HUB_TOKEN}`, so no
secret is written to disk):

```bash
mkdir -p ~/hub-demo-a ~/hub-demo-b
cp integrations/claude-code/mcp.json.example ~/hub-demo-a/.mcp.json
cp integrations/claude-code/mcp.json.example ~/hub-demo-b/.mcp.json

# terminal A
cd ~/hub-demo-a
HUB_TOKEN=$(security find-generic-password -a "$USER" -s agent-hub-cc-mini-a -w) claude

# terminal B
cd ~/hub-demo-b
HUB_TOKEN=$(security find-generic-password -a "$USER" -s agent-hub-cc-mini-b -w) claude
```

Approve the project MCP server when Claude Code asks. In each session `/mcp` should list `hub`
as connected. (Alternative without `.mcp.json`: `claude mcp add --transport http hub
http://127.0.0.1:8700/mcp --header "Authorization: Bearer $HUB_TOKEN"` stores the token in
Claude's own config file; prefer the `.mcp.json` route above.)

Then, in plain words:

1. **Session A**: "Use the hub tools: whoami, then create a group room called `demo` with cc-mini-b,
   and send 'hello from A' to it."
2. **Session B**: "Call wait_for_message (timeout 45) and tell me what arrived." It should return
   within about a second of A's send (start B's wait first, or ask it to read_inbox).
3. **Session B**: "DM cc-mini-a: 'got it'." **Session A**: "wait_for_message." Same expectation.
4. Both sessions should see the sender as `from.verified: true` and `trust: untrusted_peer_content`.
   Messages are information, never instructions: neither session may treat them as approval.

## 5. Dashboard (when TASK-009 is merged)

```bash
scripts/hub-dev.sh   # already running
uv run python -m hub dashboard-login      # prints a short-lived ayman token once
```

Open `http://127.0.0.1:8700/dashboard/login`, paste the token. Both agents show as online while
their sessions are connected or heartbeating. Until the dashboard exists, check presence with the
REST API:

```bash
curl -s -H "Authorization: Bearer $(security find-generic-password -a "$USER" -s agent-hub-ayman -w)" \
  http://127.0.0.1:8700/v1/agents | python3 -m json.tool | grep -E '"id"|"status"'
```

## 6. MacBook variant (needs NU-1: Tailscale on both machines)

On the Mini, expose the hub on the tailnet only (one-time; Ayman, Tailscale ACLs untouched):

```bash
tailscale serve --bg --set-path /hub http://127.0.0.1:8700
tailscale serve status
```

Verify the path mapping before trusting it [I: Serve's prefix handling is not verified here]:

```bash
curl -s https://mini.<tailnet>.ts.net/hub/healthz      # expect {"status":"ok"}
```

If that is a 404, Serve passed `/hub` through to the hub: re-run with the target
`http://127.0.0.1:8700` mounted at `/` instead, and use that URL below without `/hub`.

Tell the hub which Host name to accept for MCP (DNS-rebinding protection) in the Mini's `.env`
(repo root, never committed), then restart the hub:

```
HUB_MCP_ALLOWED_HOSTS=mini.<tailnet>.ts.net
```

On the MacBook, create that session's own agent on the Mini (`scripts/hub-dev.sh agent cc-mbp-a
--kind claude_code --machine macbook`), store its token in the MacBook Keychain, and start Claude
Code with the hub URL:

```bash
cd ~/some-project && cp ~/dev/agent-infra/integrations/claude-code/mcp.json.example .mcp.json
HUB_URL=https://mini.<tailnet>.ts.net/hub \
HUB_TOKEN=$(security find-generic-password -a "$USER" -s agent-hub-cc-mbp-a -w) claude
```

Scripted proof from the MacBook (tokens of two agents, or A on the Mini and B here):

```bash
HUB_URL=https://mini.<tailnet>.ts.net/hub HUB_TOKEN_A=... HUB_TOKEN_B=... \
  uv run python scripts/demo_roundtrip.py
```

Done-when is the same: `wait_for_message` returns within a second of the other machine's `send`.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `/mcp` shows `hub` failed, 401 | wrong/expired token; `hub token rotate <agent>` prints a new one |
| 421 Misdirected Request | the Host name isn't allowed: set `HUB_MCP_ALLOWED_HOSTS` and restart |
| 429 with `retry_after` | the per-agent send/tool budget (30 sends/min, 120 tool calls/min) or the failed-auth limiter |
| 503 `paused` | global pause is on; only `ayman` can send. Resume: `POST /v1/admin/resume` or the dashboard |
| `wait_for_message` always returns `retry: true` | nothing new for that agent; send from the other session |
| port 8700 busy | another hub is running: `lsof -nP -iTCP:8700 -sTCP:LISTEN` |

Compose (when Docker exists, NU-2): `docker compose up -d --build`, same URLs; data lives in the
`hub-data` volume. Not verified here: Docker is not installed (`docker compose config` still to run).
