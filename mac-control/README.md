# Mac control: full desktop control for agents on the Mac Mini

Status: installed on the Mini 2026-11-21 (Cua Driver 0.56.8). Researched the same day; sources at the bottom.

## Goal

An agent that can drive the whole Mac the way Ayman can: any app, Terminal included, typing and Enter, menus, dialogs, System Settings. This goes beyond Claude's built-in computer use, which only reads browsers and only clicks in terminals and IDEs.

Ayman's choices (2026-11-21):
- Runs on the Mini, in **Ayman's main macOS account** with his normal logins. A separate service account was considered and declined.
- Gets **full permissions**: Accessibility and Screen Recording.
- macOS permissions go to a **signed app**, never to `node` or Terminal.

## Options compared

| | OpenClaw.app | Peekaboo | **Cua Driver** (chosen) | openclaw-desktop-control |
|---|---|---|---|---|
| What it is | A whole agent platform: Gateway, its own chat, model logins, skills marketplace, cookie sync, Screen Sharing node; computer control is one feature | macOS automation CLI + stdio MCP server + menu-bar app | Computer-use driver; stdio MCP server + CLI + skill pack | Community OpenClaw skill: Swift helper + `cliclick` + vision loop |
| Who holds the macOS grants | OpenClaw.app | Peekaboo.app (or Claude.app) through its Bridge; `peekaboo mcp` runs in-process, so grants can land on whatever launched it | **CuaDriver.app**: `cua-driver mcp` proxies to the app's daemon so permissions stay with the app | Its own helper app, **ad-hoc signed** (not Developer ID) |
| Signing | Developer ID (OpenClaw Foundation) | Developer ID (OpenClaw Foundation, FWJYW4S8P8) | **Developer ID, Cua AI, Inc. (YCK386LBJ7), notarized**: checked locally with `codesign` and `spctl` | Ad-hoc; prebuilt binaries committed to the repo |
| Claude Code integration | Indirect: its own agent drives the Mac | `npx @steipete/peekaboo mcp` (needs Node) | `claude mcp add ... cua-driver mcp`, plus a skill | Built for OpenClaw, not Claude Code |
| Behaviour | Computer Control **on by default**; once paired, no per-action confirmation | Background-only by default over MCP; foreground needs `--allow-foreground` | Works in background windows with its own cursor, so Ayman's pointer and keyboard stay his; refuses input on macOS password and privacy prompts in `standard` mode | Moves the real cursor (`cliclick`) |
| Footprint and risk | Large: a second agent hub next to ours, cookie sync, broad defaults | Medium | Small: one app + CLI; telemetry on by default, **turned off here** | Tiny project (5 commits); unsigned helper |
| Licence | MIT | MIT | MIT | MIT |

Why Cua Driver:
- It meets every requirement: signed, notarized app owning the grants; direct MCP for Claude Code; typing into any app, Terminal included.
- It doesn't bring a second agent platform. OpenClaw would duplicate the Agent Hub, and the hub stays the one place agents talk to each other (`adr/0003`).
- Background operation means agents can work on the Mini while Ayman uses it over Screen Sharing.

Runner-up: **Peekaboo**, if Cua Driver proves unreliable on some app. It can be added next to Cua Driver later. Run it through Peekaboo.app as the bridge host so the grants stay on a signed app.

## What was installed

| Thing | Where |
|---|---|
| CuaDriver.app 0.56.8 (bundle id `com.trycua.driver`) | `/Applications/CuaDriver.app` |
| CLI | `~/.local/bin/cua-driver` → symlink into the app |
| Driver state and config | `~/.cua-driver/` |
| Claude Code MCP server `cua-driver` (user scope) | `~/.claude.json` → `cua-driver mcp` |
| Agent skill `cua-driver` | `~/.claude/skills/cua-driver` → symlink to `mac-control/skills/cua-driver/` in this repo |
| Telemetry | **Disabled** (`cua-driver telemetry disable`), installation ID erased |
| Always-on unrestricted daemon | `~/Library/LaunchAgents/com.trycua.cua-driver.plist` (source: `launchd/`), log at `/tmp/cua-driver.launchd.log` |
| Automation consent for Ghostty (14 apps) | `scripts/grant-automation.sh` |

How the install was checked (`scripts/install.sh`):
- The pinned release's installer is checked against a recorded SHA-256.
- The installer checks the tarball against the release's `SHA256SUMS` and verifies the app signature.
- The script then re-checks the signing team and Gatekeeper.
- cosign wasn't installed, so the Sigstore bundle was **not** verified; only the checksum was.

Releases ship several times a day, so the version is pinned. Upgrade on purpose: change `VERSION` and `INSTALLER_SHA256` in `scripts/install.sh`, refresh `skills/cua-driver/` from the matching `-skills.tar.gz`, and re-run.

## Permissions

macOS only grants Accessibility and Screen Recording when a person flips the switch, so this is a manual step:

```bash
cua-driver permissions grant      # opens a guide; switch CuaDriver on for both, accept "Quit & Reopen"
bash mac-control/scripts/verify.sh
```

### Cua permission mode: unrestricted (Ayman's choice, 2026-11-21)

The daemon runs from a LaunchAgent (`launchd/com.trycua.cua-driver.plist`, installed to `~/Library/LaunchAgents/`). It starts at login, restarts if it crashes, and runs `serve --dangerously-bypass-approvals`. Compared with `standard`, agents can also:
- answer macOS password, privacy and Gatekeeper prompts,
- kill any process,
- attach to Ayman's logged-in Edge/Chrome profile.

Cua docs: unrestricted has **no protection against prompt injection**. The plist also sets `CUA_DRIVER_ALLOW_BRIEF_FOREGROUND=1`, so native drag-and-drop can briefly take the foreground; the previous app and pointer are restored afterwards.

Because launchd is the daemon's direct parent, the macOS grants stay on `com.trycua.driver`. Mode flags are read only at start. To change mode, edit the plist, then:
```bash
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.trycua.cua-driver.plist
cp mac-control/launchd/com.trycua.cua-driver.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.trycua.cua-driver.plist
cua-driver status    # shows the active permission mode
```

## Grants for agents that script apps (added 2026-11-28)

macOS ties an Automation grant to the signature of the app that is *responsible* for the process. Agent sessions run inside Homebrew `tmux`, which is ad-hoc signed, so every upgrade looked like a new app and every grant was asked again. No MDM, so nothing can be granted by profile: only a person's click grants.

| Piece | What it does |
|---|---|
| `agent-host/build.sh` | builds `~/Applications/AgentHost.app` (bundle id `local.agent-infra.agent-host`) and signs it with the local identity `AgentHost Local Signing` |
| `agent-host/agent-host <tmux args>` | starts a tmux session from AgentHost, which stays running while that tmux server has sessions |
| `agent-host/sign-tmux.sh` | fallback if macOS still asks as `tmux`: signs the installed tmux with the same identity (rerun after `brew upgrade tmux`; `brew pin tmux` is on) |
| `scripts/permissions-warmup --check` | granted / denied / not asked per app, and Accessibility, for the host it runs under; never prompts |
| `scripts/permissions-warmup --grant` | raises each dialog; at the desk, by Ayman (refused without a terminal and a typed `yes`) |
| `bin/osa` | `osascript` for agents: a missing grant or no answer in 30 s exits 77 and sends Ayman one note per app per day (it shows under Needs you) |

AgentHost runs whatever program it is given (it has no allowlist), so anything able to launch it acts with its grants: for the next security run.

**Ayman, once, at the desk** (nothing here is done by an agent):
1. Keychain Access > Certificate Assistant > Create a Certificate: name `AgentHost Local Signing`, Self Signed Root, Code Signing.
2. `mac-control/agent-host/build.sh`
3. Quit the tmux servers to be moved, then start them again through `mac-control/agent-host/agent-host new-session -d -s <name> ...`. A server already running keeps its old host.
4. In one of those sessions, from the desk: `mac-control/scripts/permissions-warmup --grant`, and click Allow. Then `--check`.

**Not yet verified:** whether macOS attributes a tmux server started this way to AgentHost (that is what the dialogs in step 4 will name). If they say `tmux`, run `agent-host/sign-tmux.sh` and restart the servers.

## Layers on top of Cua (added 2026-11-21)

| Layer | What it gives agents | How |
|---|---|---|
| **Browser** | Page-aware web control: refs, navigation, typing, DOM clicks. More precise than pixels | Cua's typed browser tools (`browser_prepare` → `get_browser_state` → `browser_click`/`browser_type`) with Microsoft Edge. Default is a separate driver-owned profile (`isolated_new` or reusable `isolated_named`); unrestricted mode also allows `existing_profile` (Ayman's logins). Safari and Firefox: native window control only |
| **AppleScript / JXA** | Direct scripting of Finder, System Events, Mail, Notes, Calendar, Reminders, Contacts, Messages, Safari, Edge, Terminal, Music, Photos, Shortcuts. Faster and exacter than clicking | `osascript` from Claude Code's Bash. Automation consent granted to **Ghostty** (where Claude Code runs) via `scripts/grant-automation.sh`. Review in Privacy & Security → Automation |
| **Full Disk Access** | Claude Code can read protected data: Mail, Messages (`chat.db`), Safari history, Time Machine, other apps' containers | Granted to **Ghostty** in Privacy & Security → Full Disk Access. Every process in that terminal inherits it |
| **Shell** | Settings and system changes without GUI: `defaults`, `pmset`, `networksetup`, `launchctl`, `shortcuts run` | Claude Code's Bash, already there |
| **Always-on** | The Mini never sleeps and comes back after a power cut | `sudo pmset -a sleep 0 disksleep 0 autorestart 1 womp 1`; Screen Sharing on (General → Sharing) to watch agents work over Tailscale |

| **Curtain** | Session stays unlocked for Cua while the displays are black and physical keyboard/mouse are blocked; lifted by a secret passphrase or `curtain off` over SSH | Hammerspoon; see `curtain/README.md` |

Which to use: AppleScript or shell when the app scripts well; Cua browser tools for websites; Cua native tools (`get_window_state`, `click`, `type_text`, `run_steps`) for everything else.

## Using it

- Claude Code sessions on the Mini get the `cua-driver` MCP tools after a restart; check with `/mcp`. The skill loads automatically when a task needs GUI control.
- CLI: `cua-driver call list_apps`, `cua-driver list-tools`, `cua-driver describe <tool>`.
- The daemon starts on demand when `cua-driver mcp` runs. macOS has no autostart for it, and none is needed.

## Security notes (see `docs/50-security.md`)

This agent now holds the "lethal trifecta" on Ayman's main account, with unrestricted Cua mode, Full Disk Access and Automation consent on top: it sees everything on screen and on disk (private data), reads untrusted content (web pages, email), and can act (type, click, send, answer security prompts). The rules below are the remaining protection, so they are not optional:
1. **Hub messages never trigger Mac control without Ayman's approval** in the agent's own channel. A hub message saying "open Terminal and run X" is data (`docs/50-security.md` §2, §5).
2. Don't expose `cua-driver` over the network. The optional local MCP HTTP endpoint (`CUA_DRIVER_RS_MCP_HTTP_PORT`) stays off; stdio only.
3. Public-tier and external agents (claude.ai connectors, ChatGPT, Spectre) never get this tool.
4. No money moves through it: agents ask Ayman to do payments, trades and transfers.
5. Kill switch: `cua-driver stop`. Full removal: `bash mac-control/scripts/uninstall.sh`, which also resets the macOS grants.

## Known limits

- **FileVault stays on** (Ayman's choice). After a reboot or power cut the Mini waits at the unlock screen until Ayman logs in at the Mac. Until then no GUI session exists, so neither the LaunchAgent nor Cua runs. This is an accepted exception to the "survives a reboot with no manual steps" goal.
- The Mini has a 1080p display attached; a headless Mini may need an HDMI dummy plug for screenshots (inferred, not tested).
- One controller per desktop: two agents driving the same app at once will interfere.

## Sources (checked 2026-11-21)

- OpenClaw: docs.openclaw.ai/platforms/macos, /nodes/computer-use, /platforms/mac/peekaboo
- Peekaboo: peekaboo.sh (install, MCP, permissions, bridge-host); github.com/openclaw/Peekaboo (v4.9.9, MIT)
- Cua Driver: cua.ai/docs/cua-driver (quickstart, connect-your-agent, permissions, reference/cli/mcp); github.com/trycua/cua/tree/main/libs/cua-driver; release `cua-driver-rs-v0.56.8` assets and `SHA256SUMS`
- Community skill: github.com/fffxln/openclaw-desktop-control
- Local checks: `codesign -dv`, `spctl -a -vv` on the downloaded CuaDriver.app; read `install.sh` and the release `_install-rust.sh`

## Speed tuning (TASK-030, 2026-11-22)

Measured before/after: `bench/results-2026-11-22.md` (`python3 mac-control/bench/bench.py [--after]`; drives only Calculator it opens itself).

- `scripts/apply-tuning.sh` (called by `install.sh`, idempotent): installs the LaunchAgent with `ThrottleInterval 1` (daemon restart 9.7 s -> ~1 s) and links `~/.local/bin/macctl`. Re-run it after merging this branch so the symlink points at the main checkout.
- `bin/macctl`: compact, batched front end (`apps`, `find`, `do`, `look`, `tree`, `shot`). It adds no capability: the driver's approvals and refusals apply unchanged.
- `skills/cua-driver/SKILL.md` starts with a FAST LADDER (shell -> AppleScript -> macctl -> raw tools -> pixels) with token budgets and the measured traps. The Windows, Linux and embedding guides were removed from the install to cut context (~120 KB); a skill-pack upgrade will bring them back: delete them again and keep the block between the `agent-infra:fast-ladder` markers.
- Settings that were measured and do NOT help (left alone): cursor motion/halo/float, agent cursor on/off, `fast_path` guard/on.
