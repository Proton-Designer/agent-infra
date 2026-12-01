# Proposal: adding a machine to the hub in one step

Status: brainstorm, not decided (Ayman 2026-12-01: "later on when we systemize this so that other people can use it there needs
to be a much more efficient and truly seamless way of adding more machines to the hub"). Nothing here is built.

## 1. What it takes today (the MacBook, 2026-12-01)

The MacBook joined at 20:19 UTC after `scripts/setup-macbook.sh --skip-node`. What a person had to do:

| Step | Friction |
|---|---|
| Install and sign in to Tailscale, same tailnet as the Mini | a second account/app to understand; the hub is unreachable without it |
| Get the repo onto the machine | the repo has no remote: `git clone mini.<tailnet>:dev/agent-infra` over ssh, so ssh login to the Mini is needed |
| Run a bash script from the repo | macOS + bash + `security` only; prerequisites checked one at a time, fail, rerun |
| Mint a token **on the Mini** (`prod.sh hub agent create …`) and paste it at a hidden prompt | two machines, two terminals, a secret on the clipboard; the slowest and most error-prone step |
| Plugin marketplace add + install, `.zshenv` edits | three different config places |
| Brain MCP added with `--header "Authorization: Bearer <token>"` | the token ends up in plain text in Claude Code's user config |
| Restart Claude Code | easy to forget; nothing tells you it worked |
| Optional hub-node LaunchAgent | a second token and a second decision ("always on or not?") |

Root causes: the client is "the whole repo", the credential is made on a different machine than the one that uses it, and the
network (Tailscale) is a separate prerequisite the hub knows nothing about.

## 2. Goal

- One command (or one click) on the new machine, one approval tap by the owner. Under 2 minutes end to end.
- No secret ever copied, pasted, printed or stored in plain text.
- No repo clone on clients. The repo stays on the server.
- Works for a laptop that sleeps (client only) and for an always-on box (node), chosen by a toggle, changeable later.
- Works for people other than Ayman (an invited user's machines belong to that user) and on macOS, Linux and Windows.
- Removing a machine is one click and cuts every credential it held.

## 3. Patterns worth borrowing (known prior art)

- **Device authorization grant (OAuth RFC 8628)**, as in `gh auth login`, `az login --use-device-code`, TV sign-in: the device
  shows a short code and polls; the user approves on a device that is already signed in; the device receives its own token.
  Nothing is copied between machines.
- **Tailscale `tailscale up`**: the CLI prints a login URL; approving it in the browser admits the node. Auth keys (one-off,
  pre-approved, tagged, expiring) do the same unattended.
- **kubeadm join / Docker Swarm / Portainer agent**: the server issues a short-lived join token; the joiner presents it once
  and gets a long-lived per-node identity.
- **Syncthing**: each device has a key pair; the other side approves the device id once.
- **Claude Code plugins**: a plugin can ship slash commands, hooks and MCP config, so the client can be "install one plugin".

## 4. Options

### A. "Join" plugin + device code (recommended direction)
1. On the new machine: `claude plugin marketplace add <public marketplace URL>` and `claude plugin install agent-hub`. Or, later,
   one curl/uvx line that does both.
2. In Claude Code: `/hub-join` (or `agent-hub join` in a terminal). It asks the hub's public join endpoint for a device code
   and shows `Join code: KJ7-4QP · open <hub>/join or approve on your phone`.
3. The owner gets a **Needs you** card: "New machine 'Ayman's MacBook' (macOS, Claude Code 2.x) wants to join. Approve / Deny",
   with the code shown so it can be matched. One tap.
4. The machine's poll returns its own machine credential. It goes straight into the OS keychain (macOS Keychain, libsecret,
   Windows Credential Manager) and is never shown.
5. The plugin configures hub and Brain MCP itself, reading the credential from the keychain at start through a small helper,
   so no token sits in a config file. It then calls `whoami`, and the console shows the machine under Agents.
6. A toggle on the machine's card: "Always on (wake sessions here)" installs or removes the hub-node service.

Pros: one command, one tap, no copy/paste, no repo. Cons: needs a public join endpoint (Funnel already exists for the public
app; the join endpoint would be rate-limited, code-bound and expire in about 10 minutes) and a credential helper per OS.

### B. Invite link from the console
The owner clicks "Add a machine" and gets a one-time link or QR (expires in 15 min, one use). On the new machine, opening the
link downloads a tiny installer, or shows the one command with the join token embedded. Fastest when the owner IS the person at
the new machine. Weaker: the link is a bearer secret while it lives (mitigated by single use + short expiry + device approval).

### C. Tailscale-native identity
Use the tailnet itself as identity: the hub reads `tailscale whois` for the connecting peer and maps tailnet node → machine.
Join = add the device to the tailnet (Tailscale handles approval); the hub then issues a machine credential on first contact.
Elegant for Ayman's own devices; poor for other people (they must join HIS tailnet or he must share nodes) and it ties the hub
to one network vendor (against ADR 0009's spirit of account independence).

### D. Keep the script, polish it
Ship the client as a standalone package (`uvx agent-hub-client setup`), not the repo; add the device-code step for the token;
keep Tailscale as a prerequisite. Cheapest; still two apps and a terminal.

## 5. Recommendation

A, with B as the shortcut when the owner sets up his own machine, and C optional as a bonus "already on my tailnet: approve
without a code". Order of work:
1. Machine credential model: a `machines` record (name, OS, owner, created, last seen, always-on flag) that owns its agents;
   revoke = all its agents' tokens die. Today a machine is only a text field on agents.
2. Join endpoint + device-code flow + Needs-you approval card (reuses the existing Needs-you kinds: a one-tap choice).
3. Keychain credential helper and a plugin-driven MCP config with no token in files; fixes the Brain header leak above.
4. Publish the plugin marketplace from a URL so no repo clone is needed.
5. "Always on" toggle that installs/removes hub-node remotely through the plugin.
6. Multi-user: invites, per-user machine lists, the owner sees all (this touches the trust model in `docs/50-security.md`).
7. Linux and Windows helpers.

## 6. Open questions for Ayman

- Network: keep Tailscale mandatory, or allow machines in over the public endpoint (with device approval + per-machine
  credential) so other people never need Tailscale?
- Who approves an invited user's machine: that user, the owner, or both?
- Is "other people" a few trusted collaborators (one hub, shared) or separate customers (one hub each)? That decides tenancy.
- Should a machine credential expire (e.g. 90 days of no use) and re-join silently with a tap?

## 7. Security notes (to settle in a security run, not now)

- Join codes: short-lived, single-use, rate-limited per IP; the approval card shows OS/IP/time so a phished code is noticeable.
- Machine credential: stored only in the OS keychain; scoped to that machine's agents; rotatable; never owner trust.
- The public join endpoint never reveals whether a name exists and never accepts a token pasted in a URL.
- CLAUDE.md rules still hold: identity from the token, never from a message body; nothing bound to 0.0.0.0.
