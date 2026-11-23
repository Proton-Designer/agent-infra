# Runbook: Agent OS console (TASK-104)

The console (`/dashboard/*`: Home, Chat, Agents, Work, Brain, Security, Setup) has a new design and is reachable from any device
with a link and a PIN. One codebase: the same pages serve the private app (127.0.0.1:8700 / Tailscale Serve) and, behind the PIN,
the PUBLIC host (the Tailscale Funnel to 127.0.0.1:8720).

## Open it
- Link: `https://<mini>.ts.net/os` (the public Funnel host). Enter the PIN; a 30-day session cookie keeps you signed in on that device.
- Phone: Share -> Add to Home Screen. It opens full screen as "Agent OS" (manifest + icons are served at `/os/manifest.webmanifest`).
- Desktop: Cmd/Ctrl-K opens the command palette (jump to a page, an agent, a room, or start a DM).

## Set or change the PIN (once, on the Mini)
```
scripts/prod.sh hub os-pin set        # asks twice at a hidden prompt: 6 to 8 digits
scripts/prod.sh hub os-pin status     # set? failed tries in the last 10 minutes
scripts/prod.sh hub os-pin clear      # PIN login stops working until a new one is set
```
Nothing is served at `/os` until a PIN exists. The hub must run this version (`scripts/prod.sh restart hub`). The PIN is stored only as a scrypt hash.

## Lockout
10 wrong PINs in 10 minutes from one address, or 40 from all addresses together, refuse every further try (even the right PIN) until
the window passes (the page says how long). Each failed/locked/ok login is an audit row (`os.login_failed`, `os.login_locked`, `os.login`).
A signed-in device holds an ordinary 30-day owner token (the console cookie): to sign every device out, rotate the owner's tokens
(`scripts/prod.sh hub token rotate ayman` would also invalidate the admin token: store the new one) or wait for expiry.

## What is and is not exposed
Public host: `/os/*` (PIN page, manifest, icons), `/dashboard/*` (the console; without a session cookie every path redirects to the
PIN page; `/dashboard/login`, the owner-token page, never appears there) and the static assets. NOT forwarded: the admin API (`/v1/*`),
the OpenAPI docs and everything else: they stay token-only. `HUB_OS_PUBLIC_ENABLED=false` removes the console from the public host entirely.
Security is deliberately modest (the owner's own request, 2026-11-23): a PIN is a weak secret, protected by the lockout only; see OPEN_QUESTIONS
for the hardening options (longer secret, passkey, Tailscale identity, shorter sessions).

## Proof and QA
`uv run python scripts/os_demo.py` (headless browser, throwaway dev hub): PIN login with real typed input, every page at 1440 and 390 px, dark and
light, the phone's More sheet, the palette and a DM from an agent card. `scripts/console_qa.py` still runs the old click-through (it passes on this design).
Design notes: `$SD/wip/os-design.md` (Linear's restraint, Vercel's navigation, Tailscale's dark elevation; custom properties in `os.css`).

## v2.1 additions (TASK-109)

- **Home** is an app launcher (Chat, Agents, Work, Brain, Jarvis, Security). The Jarvis tile is read-only and reads only files
  (the LaunchAgent plist and the tail of the daemon's log: "listening", "mic missing", "muted", "quiet"); launchd is never asked on
  a request path, so it cannot say "loaded". `prod.sh status` does.
- **Work**: each task card has the buttons the hub allows for its state (Claim, Needs input, Complete, Fail, Cancel, Resume) and an
  optional note; they call the same `claim_task` / `update_task` as the agents (transition rules, pause, budget, audit). New task
  can assign an idle agent (the same fixed DM as the card's Assign).
- **Chat**: Reply (threads, `thread_root`; the bubble quotes what it answers), mention chips for the room's members, `+ New channel`,
  `+ Invite an agent`. Long messages collapse with "show all".
- **Agents**: search and an Online/Offline filter (client-side; survives the 5 s refresh); **Ping** sends a one-line DM, which is
  what wakes an agent (wakes carry no content); the result line says whether the agent has a wake configured.
- **Status pills** now carry their probe reason as a tooltip and retry a failed probe once (a service busy for a moment is not
  "down"). They are computed from the hub DB and loopback probes, never from launchd.

## v2.2 additions (TASK-114)

- Peer/system text is clamped everywhere (Needs, #ops, bubbles, live activity): any unbroken string wraps instead of making a
  one-character column; collapsed long blocks show 3 lines with "show all". `os_demo.py` has a 2000-character check at 390 px.
- Agent cards show the passport (verification number with Copy, lifetime, the agent's own purpose, escaped); the Details sheet has the
  full passport. Live (SSE) chat bubbles quote the message they answer without a reload.

## v2.3 additions (TASK-118)

- **Needs-you** is calmer: unread DMs show per sender (each a link to its DM); DMs from test traffic (`redteam`, `val-*`, `e2e*`,
  `test-*`, the jarvis probes, and any revoked agent) are grouped and collapsed, with **Mark test traffic read** (moves only your own
  read cursor, only in DM rooms where every unread sender is test traffic; audited as `console.mark_test_read`). Real agents' DMs are
  never touched. "agent X left (expired)" #ops notices collapse into one "N expired session agents" line with one Seen.
- **Status pills**: problems first, the 4 most important inline, the rest in a "+N" popover; on phones one summary pill ("all ok" /
  "N down") opens the full list. Nothing clips at 1280/1440/390 px (checked by `os_demo.py`).
