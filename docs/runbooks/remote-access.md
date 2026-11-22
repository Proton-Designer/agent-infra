# Private remote access to the Mini over Tailscale (TASK-039)

Everything here is **tailnet-only** (Tailscale Serve, never Funnel). Only the public MCP endpoint is on the internet (ADR 0010, `scripts/tailscale-expose.sh`). `check` FAILS if any of these ports is funnelled.

Tailscale on the Mini is a **userspace** `tailscaled` (LaunchAgent `com.agent-infra.tailscaled`, CLI wrapper `~/.local/bin/ts`). There is no TUN interface, so a connection to the Mini's tailnet name only reaches a local service if tailscaled itself handles it: Serve (below), Tailscale SSH, or Funnel. Plain `ssh mini…` to port 22 or `vnc://` to 5900 reach nothing until one of the sections below is set up.

## 1. Neo4j Browser (from the MacBook)

```
scripts/tailscale-expose.sh apply            # also publishes both ports; apply --no-neo4j skips them
scripts/tailscale-expose.sh check --require --require-neo4j
scripts/tailscale-expose.sh off              # removes them with the rest
```

| What | Tailnet address | Forwards to |
|---|---|---|
| Neo4j Browser | `https://mini.tail497910.ts.net:7473` | `http://127.0.0.1:7474` |
| bolt (TLS terminated by tailscaled) | `bolt+s://mini.tail497910.ts.net:7687` | `tcp://127.0.0.1:7687` |

Underlying commands (syntax checked 2026-11-22 against [tailscale serve](https://tailscale.com/docs/reference/tailscale-cli/serve): Serve accepts any port; only Funnel is limited to 443/8443/10000):
`ts serve --bg --yes --https=7473 http://127.0.0.1:7474` and `ts serve --bg --yes --tls-terminated-tcp=7687 tcp://127.0.0.1:7687`.

Using it: open the Browser URL, and in "Connect URL" type **`bolt+s://mini.tail497910.ts.net:7687`** (the Browser is an https page: it needs an encrypted websocket, which is why bolt is TLS-terminated with the tailnet certificate rather than raw TCP). User `neo4j`, password = `~/.config/agent-infra/neo4j-password` on the Mini. Neo4j authentication must stay ON: `apply` refuses to publish otherwise (see below). The tailnet is the only network barrier, so every tailnet member (including shared-in nodes) could reach 7473/7687: limit them to the MacBook with a tailnet ACL/grant (Ayman's step).

Nothing in `neo4j.conf` is changed: tailscaled connects to 127.0.0.1 and Neo4j stays bound to loopback (`prod.sh status` audits 7474/7687 as loopback-only). If the Browser pre-fills a `localhost` connect URL (Neo4j advertises its address through discovery), just overwrite it; making it automatic would need `server.bolt.advertised_address=mini.tail497910.ts.net:7687` in `neo4j.conf` (+ a Neo4j restart), which we deliberately did not do. **Not verified live** (NU-1): that the Browser connects through the forward; the check and tests use a fake tailscale.

## 2. SSH into the Mini (Remote Login is on)

Userspace tailscaled has no TUN, so `ssh mini…` to port 22 only works through a Serve TCP forward (or Tailscale SSH). The script installs the forward:

```
scripts/tailscale-expose.sh apply --ssh --vnc     # production: Neo4j + ssh + screen sharing
ssh aymanmohammed@mini.tail497910.ts.net          # from the MacBook
```
`--ssh` = `ts serve --bg --yes --tcp=22 tcp://127.0.0.1:22` (raw TCP, tailnet only, never funnelled; `check` FAILS if :22 is). **sshd's configuration is not touched** by anything here: make sure `PasswordAuthentication no` (key only) is set yourself before relying on it; the forward exposes the login surface to every tailnet node, so **narrow it with a tailnet ACL/grant to the MacBook** (an ACL change, Ayman's step, NU-17). Remove it: `apply` without `--ssh` (declarative) or `off`.

Alternative: Tailscale SSH (`ts set --ssh`, open-source tailscaled only; needs a tailnet `ssh` policy rule, hangs existing SSH sessions to the Tailscale IP, one community report of VNC/SMB then prompting for the macOS password: [docs](https://tailscale.com/kb/1193/ssh)). Not used by default.

## 3. Screen Sharing / VNC and curtain mode (Screen Sharing is on)

`apply --vnc` = `ts serve --bg --yes --tcp=5900 tcp://127.0.0.1:5900` (same rules). From the MacBook: Finder > Go > Connect to Server > `vnc://mini.tail497910.ts.net`, log in with the Mini user's macOS account (strong password; ACL-limit to the MacBook).

**Curtain** (black cover on the Mini's display while you work remotely) is `mac-control/curtain` (Hammerspoon): lift it over SSH with `~/.local/bin/curtain off`, restore it with `curtain on`, `curtain status` shows it (see `mac-control/curtain/README.md` and the MacBook runbook, check 2). It is not Apple Remote Desktop's curtain mode.

## What `apply` / `check` guarantee

| Port | Forward | Flag (default) | `check --require-…` |
|---|---|---|---|
| 7473 / 7687 | Neo4j Browser (https) / bolt+s | on, `--no-neo4j` skips | `--require-neo4j` (exit 4) |
| 22 | tcp -> 127.0.0.1:22 | off, `--ssh` | `--require-ssh` (exit 5) |
| 5900 | tcp -> 127.0.0.1:5900 | off, `--vnc` | `--require-vnc` (exit 5) |

- `apply` is **declarative**: forwards you did not ask for are removed (so dropping a flag closes it). `off` removes everything and exits 1 if a forward is still there (it prints the tailscale error instead of "not present").
- A bare `apply` (no `--ssh`/`--vnc`) would close those forwards, so it **refuses to do that from inside an ssh session that came in through the forward** (`SSH_CONNECTION` is loopback) unless you pass `--force`. `scripts/tailscale-expose.sh ports` prints what is published (`neo4j=on ssh=on vnc=off`).
- `apply --ssh` prints a NOTE (reachable from every tailnet node: ACL it to the MacBook) and reads the effective sshd config with `sshd -G`: **it WARNS if password or keyboard-interactive login is on** (this Mini: `PasswordAuthentication yes` when I looked) and never edits sshd config; fixing it is Ayman's (NU-17).
- If Neo4j is down when you apply, its ports are **skipped with a warning** (never published unverified) and the public endpoint is still applied; an earlier Neo4j publish is left alone.
- `apply` **refuses to publish Neo4j** unless Neo4j rejects an unauthenticated request (an empty transaction POSTed to `127.0.0.1:7474` must get 401/403; if it answers or cannot be reached, nothing is changed). `check --require-neo4j` repeats the probe (a violation of the funnel rules still wins, exit 1).
- Only 22, 5900, 7473 and 7687 (to 127.0.0.1) are "ours"; any other Serve forward or path is a `WARN`. Funnel stays 443 -> 127.0.0.1:8720 only; a funnelled 22/5900/7473/7687 is a violation.
- The `serve status --json` shape of a TLS-terminated forward was assumed (`TCPForward: "127.0.0.1:7687"` + `TerminateTLS`); a `tcp://` prefix is accepted too. After the first live apply, paste `ts serve status --json` into the fake as the fixture (NU-1).

## Security summary
All of 7473, 7687, 22, 5900 are Serve (tailnet) forwards; none is funnelled. `scripts/tailscale-expose.sh check` (also run by `prod.sh status` and the exposure watch) fails loudly if any is. Tailnet members can reach them: keep the tailnet to your own devices and narrow with ACLs; key-only sshd is your setting.
