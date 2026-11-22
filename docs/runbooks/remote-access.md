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

Using it: open the Browser URL, and in "Connect URL" type **`bolt+s://mini.tail497910.ts.net:7687`** (the Browser is an https page: it needs an encrypted websocket, which is why bolt is TLS-terminated with the tailnet certificate rather than raw TCP). User `neo4j`, password = `~/.config/agent-infra/neo4j-password` on the Mini. Neo4j authentication must stay ON (`cypher-shell` without a password must be refused): the tailnet is the only network barrier.

Nothing in `neo4j.conf` is changed: tailscaled connects to 127.0.0.1 and Neo4j stays bound to loopback (`prod.sh status` audits 7474/7687 as loopback-only). If the Browser pre-fills a `localhost` connect URL (Neo4j advertises its address through discovery), just overwrite it; making it automatic would need `server.bolt.advertised_address=mini.tail497910.ts.net:7687` in `neo4j.conf` (+ a Neo4j restart), which we deliberately did not do. **Not verified live** (NU-1): that the Browser connects through the forward; the check and tests use a fake tailscale.

## 2. SSH into the Mini

Two ways; pick one.

**A. Tailscale SSH (recommended).** tailscaled itself serves SSH, so userspace mode works, and access is governed by tailnet identity, not keys.
```
ts set --ssh          # on the Mini; needs the open-source tailscaled (we run it)
ts status --json | grep -i ssh   # SSH host keys appear when it is on
ssh ayman@mini.tail497910.ts.net            # from the MacBook (tailnet name; user = the Mini's macOS user)
```
Needs a tailnet policy `ssh` rule (e.g. `{"action":"accept","src":["autogroup:member"],"dst":["autogroup:self"],"users":["autogroup:nonroot","root"]}` or narrower): **an ACL change, so Ayman's step** (NEEDS-USER). Caveats from [Tailscale SSH](https://tailscale.com/kb/1193/ssh): macOS is supported with the open-source tailscaled only; `ts set --ssh` hangs existing SSH sessions to the Tailscale IP; one community report says VNC/SMB clients then prompt for the macOS password. Turn off: `ts set --ssh=false`.

**B. macOS Remote Login (sshd) behind a Serve TCP forward.** System Settings > General > Sharing > Remote Login (Ayman). Then on the Mini: `ts serve --bg --yes --tcp=22 tcp://127.0.0.1:22` and `ssh ayman@mini.tail497910.ts.net` (key auth; disable passwords in `sshd_config`). Remove: `ts serve --tcp=22 off`. `check` will print a `WARN private tcp forward :22` (not one of ours; tailnet only), by design.

## 3. Screen Sharing / VNC

Enable in System Settings > General > Sharing > Screen Sharing (Ayman's step), then forward it: `ts serve --bg --yes --tcp=5900 tcp://127.0.0.1:5900`, and from the MacBook `open vnc://mini.tail497910.ts.net` (Finder > Go > Connect to Server). Remove with `ts serve --tcp=5900 off`. macOS asks for the Mini user's login; use a strong password and keep the tailnet ACL tight. A `WARN private tcp forward :5900` in `check` is expected.

**Curtain mode** (blank the Mini's own display while you control it) is an Apple Remote Desktop / Remote Management feature, a client-side toggle in a client such as Screens (it does not work with plain Screen Sharing, and Apple's UI does not allow both on at once). I found **no documented command-line switch** for it, so "curtain off/on over SSH" is **not verified**. What is documented: Remote Management can be switched on/off from the shell with Apple's `kickstart` (needs sudo):
```
K=/System/Library/CoreServices/RemoteManagement/ARDAgent.app/Contents/Resources/kickstart
sudo $K -activate -configure -access -on -users ayman -privs -all -restart -agent -menu    # on
sudo $K -deactivate -stop                                                                     # off
```
Treat these two lines as unverified until Ayman runs them once (NEEDS-USER); the curtain itself is then a toggle in the viewer's connection options. If the Mini's screen must not be visible and curtain is unavailable, fall back to locking it (Ctrl-Cmd-Q) from the VNC session.

## Security summary
All of 7473, 7687, 22, 5900 are Serve (tailnet) forwards; none is funnelled. `scripts/tailscale-expose.sh check` (also run by `prod.sh status` and the exposure watch) fails loudly if any is. Tailnet members can reach them: keep the tailnet to your own devices and use ACLs.
