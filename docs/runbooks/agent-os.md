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
