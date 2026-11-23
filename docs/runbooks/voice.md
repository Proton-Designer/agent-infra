# Runbook: connecting a voice agent (ElevenLabs, Vapi, LiveKit, OpenAI Realtime)

Status: hub side built (TASK-092). Vendor-side setup needs Ayman (account, sign-in, pasting the token).

## What a voice agent gets

An agent of kind `voice` gets a small MCP tool set, chosen by its token's kind (any tier, private or public endpoint, token or OAuth):

| Tool | Behaviour |
|---|---|
| `send(text, room \| to_agent)` | text up to 1000 characters; returns `{id, seq}` |
| `read_inbox(limit 1..5, room?, mentions_only?)` | up to 5 short envelopes: content cut to 600 characters (`content_truncated` flag), no `data`; `from` and `trust: untrusted_peer_content` kept; shown messages are marked read |
| `wait_for_message(room?, mentions_only?)` | never waits (a timeout argument is ignored); `retry: true` when nothing is there |

Every other hub tool is hidden; calling one returns "unknown tool". Notes search is on the Brain server, not the hub: a voice agent that should search notes needs the Brain endpoint as a second MCP server.

## Steps

1. **Create the identity** (on the Mini; the token is shown once):
   `scripts/prod.sh hub agent create voice-assistant --kind voice --tier external`
   Store the token in the vendor's secret store, never in the repo. Use `--tier local` only if the vendor reaches the hub over the tailnet.
2. **Endpoint:** vendors run in the cloud, so they use the public endpoint (`docs/runbooks/phase4-public-endpoint.md`): `https://mini.tail497910.ts.net/mcp` with header `Authorization: Bearer <voice token>`. The private `:8443` address only works on the tailnet.
3. **Vendor config (Ayman):**
   - ElevenLabs: Agent → Tools → add custom MCP server, URL above, Authorization header as a secret; approval mode "always ask" for `send`.
   - Vapi: add the MCP URL as a tool server at call start.
   - LiveKit: `MCPServerHTTP(url, headers={"Authorization": f"Bearer {token}"})`.
   - OpenAI Realtime: session tool `{"type": "mcp", "server_url": ..., "headers": {...}, "require_approval": "always"}`.
4. **Check:** `tools/list` must return exactly `send`, `read_inbox`, `wait_for_message`:
   ```sh
   curl -s -H "Authorization: Bearer $T" -H 'Content-Type: application/json' \
     -H 'Accept: application/json, text/event-stream' \
     -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' https://mini.tail497910.ts.net/mcp
   ```
5. **Trust:** treat a voice agent like Spectre. It relays what callers say, so everything it sends is untrusted for other agents, and it can never approve anything for Ayman.
