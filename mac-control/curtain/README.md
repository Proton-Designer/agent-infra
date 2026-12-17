# Curtain: logged in and unlocked for agents, closed to whoever is at the desk

The Mini stays logged in, unlocked and awake, so Cua Driver can click and type; it can't do either behind the macOS lock screen. The curtain stops someone sitting at the Mini from using it:
- **Black cover** on every display (`hs.canvas` at screen-saver level).
- **Physical input blocked**: keyboard, mouse, trackpad, media keys. An event tap swallows every event whose source PID is 0, which is what macOS uses for hardware input.
- **Agents unaffected**: Cua Driver sends input straight to the target app, so it never passes through the event tap. Tested 2026-11-21: with the curtain up, Cua opened a Terminal window, typed a command and pressed Enter, and the command ran. Cua's window captures still show the real window; a full-screen capture is black.
- **Display never sleeps** (Hammerspoon holds the display awake). The screen saver is off (`idleTime 0`). Either would bring up the lock screen and stop Cua.

Built on Hammerspoon 1.1.1: Developer ID Chris Jones (VQCYSNZB89), notarized, pinned in `install.sh`. Accessibility is granted to Hammerspoon.app only.

## Lifting it
- **At the Mini:** type the passphrase blind, then wait about a second. There's no Enter and no field to type into; it's case-sensitive. Delete removes the last character. Only a salted SHA-256 hash and the length are stored, in `~/.config/agent-infra/curtain-secret.json` (mode 0600, never in the repo).
- **From the MacBook:** `ssh <mini> ~/.local/bin/curtain off`, over Tailscale.
- **From the iPhone:** Shortcuts → *Run Script over SSH* → host = the Mini's Tailscale name, script = `~/.local/bin/curtain off`. Make a second one for `on`.
- `curtain on | off | status` on the Mini itself. `curtain debug` logs event sources (type and PID, never characters) to `~/.config/agent-infra/curtain-debug.log` for 2 minutes.

## When it comes down by itself
- At login, if Hammerspoon starts within 10 minutes of boot.
- After 5 minutes without physical or Screen Sharing input. Cua's input doesn't count as activity.

## Pausing it (screen stays on)
- **Option (Alt) + X** on the Mini's keyboard, while the curtain is down: the idle auto-arm stops, so the screen stays on and the curtain doesn't come down. A short on-screen note confirms it. Press Option+X again to resume; the 5-minute idle countdown restarts from then.
- `curtain pause` / `curtain resume` do the same from a shell or over SSH; `curtain status` shows `"paused"`.
- Pause never lifts a curtain that is already up (use the passphrase or `curtain off`), and `curtain on` still works while paused. The pause is not kept across a Hammerspoon restart or reboot: it starts unpaused.
- Never without a passphrase set: `curtain on` refuses until `set-passphrase.sh` has run, so it can't lock you out.

## Setup
```bash
bash mac-control/curtain/install.sh        # Hammerspoon + config + `curtain` CLI
# Privacy & Security → Accessibility → Hammerspoon ON
bash mac-control/curtain/set-passphrase.sh # you type it; Claude never sees it
```

## Limits (it's a deterrent, not a lock)
- Holding the power button forces a reboot. With FileVault on, the Mini then waits at the FileVault screen and agents are down until you unlock it. With auto-login, the curtain comes back up at login.
- **Secure Input:** while an app has Secure Keyboard Entry on (a focused password field, Terminal's "Secure Keyboard Entry"), macOS hides keystrokes from event taps. During that time typing is **not** blocked, and the passphrase can't be detected. Check with `ioreg -l -w 0 | grep -c kCGSSessionSecureInputPID`.
- Screen Sharing: a remote viewer can lift the curtain by typing the passphrase in the Screen Sharing window, and Option+X works too (its input comes from Apple's Remote Management processes and only after logging in with the Mac password). The viewer sees the black cover until it lifts. Over SSH, `curtain off` still works.
- If Hammerspoon crashes or quits, the curtain is gone. Hammerspoon is set to launch at login; check with `curtain status`.
- Emergency: `ssh <mini> killall Hammerspoon` removes it immediately.
