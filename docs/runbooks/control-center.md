# Control Center: Brain and Security pages (TASK-048, CC-6)

Private app only (`/dashboard/*` on :8700 / Serve :8443), owner cookie, CSRF on every POST. Nothing here answers on the public app (a test scans the routes).

## One-time setup for the Brain page
The hub process has no Neo4j access, so it asks brain-mcp (loopback) with its own READ-ONLY identity:
```
scripts/prod.sh hub agent create console-brain --kind sdk_worker --tier local --scopes brain:read
# write the printed token to <data>/secrets/console_brain_token (chmod 600), or point HUB_CONSOLE_BRAIN_TOKEN_FILE at it
scripts/prod.sh restart hub
```
Only `brain:read` (no `brain:read_content`): the page shows titles, types, domains, counts and Drive links, never note text. `HUB_BRAIN_MCP_URL` (default `http://127.0.0.1:8710`) must be https or loopback. Optional: `HUB_CONSOLE_NEO4J_URL=https://mini.<tailnet>.ts.net:7473` adds a link to the tailnet Neo4j Browser (see remote-access.md). Without the token the page says why (`no brain token`, `token file missing or not 0600`, `brain-mcp refused the token`, `not reachable`) instead of failing.
- Calls `graph_stats`, `recent_changes` (10) and `unresolved_links` (10) through the MCP client; results are cached 60 s (a failure only 15 s), so polling tabs do not hammer brain-mcp.
- Allow-list: every field shown is picked by name; unknown keys are never read; control, bidi, zero-width and Unicode tag characters are stripped; titles are truncated; only `https://drive.google.com` / `docs.google.com` URLs become links.
- Not built: the suggested-links queue. Review them on the Mini with `scripts/prod.sh brain suggest-links --list` (there is no brain-mcp tool for them and the hub must not hold Neo4j credentials).

## Scopes and goals (TASK-053)

An owner token issued before `hub:goals` existed cannot create goals. Scopes live on the agent, so granting takes effect for its live tokens at once (no reissue):

    scripts/prod.sh hub agent grant ayman hub:goals          # add (inside the tier ceiling; exit 2 if refused)
    scripts/prod.sh hub agent revoke-scope ayman hub:goals   # remove
    HUB_TOKEN_ADMIN=... uv run python scripts/seed-goals.py --dry-run   # then without --dry-run

Both are idempotent and audited (`agent.grant` / `agent.revoke_scope`, actor `system-cli`). `seed-goals.py` creates the four starter goals by title and skips any that exist; the token is read from the environment only.

## Security page
| Section | What it does |
|---|---|
| Global pause | the existing pause/resume buttons (all sends except ayman's) |
| Connections | the OAuth approvals panel (only when the public OAuth endpoint is on) |
| Public exposure | last result and time of the exposure watch; **Check now** runs it once (audited `console.exposure_check`); "watch off" when the watch is not running in this hub |
| Ring and bridge switches | runtime kill switches stored in `slack_state` (`ring_off`, `bridge_off`). They can only turn a piece that is configured by env OFF and back ON; off needs a second click (`confirm=yes`, server enforced), on is immediate; audited `console.toggle`. Off HOLDS, it never drops: the bridge keeps its queue and the inbound watermark, the ring keeps its pending flag, everything resumes in order when switched on. Email bridge and ntfy have no switch yet |
| Tokens | permanent agents with live tokens: age, last used, expiry; flagged `rotate` past `HUB_TOKEN_ROTATE_DAYS` (90) and `expiring` within 14 days. Never a token or hash. Rotate/revoke on the Agents page |
| Audit log | newest first, filters actor / action-contains / ok-failed, "Older" pages by id. Only fixed columns plus a whitelist of scalar detail keys (`reason`, `kind`, `scope`, `ip`, `action`, `room`, `state`); everything else in `detail` is never read |

Hooks added outside the console (small): `SlackBridge.is_switched_off()` (flush and poll), `SlackRinger.tick` checks `ring_off`. `ExposureWatch.last_ok`/`last_at` (from TASK-044b) feed the exposure section.
