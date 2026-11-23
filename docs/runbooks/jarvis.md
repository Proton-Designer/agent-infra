# Runbook: Jarvis (voice assistant on the Mac mini)

Jarvis hears you ("Hey Jarvis" or a held key), answers out loud, opens apps, runs safe commands, and messages the other agents for you. Code: `~/dev/jarvis` (branch `v2`). It is a separate repo from agent-infra. It is Ayman's: nothing in it may depend on a vendor account.

## 1. What runs
| Piece | What | Where |
|---|---|---|
| Daemon | wake word + push-to-talk + speech-to-text + router | LaunchAgent `com.jarvis.l1wakeword`, `l1_wakeword/daemon.py --live-deliver` |
| Wake word | openWakeWord `hey_jarvis`, verified by whisper | in the daemon |
| Speech to text | Parakeet (MLX) for dictation, whisper-server (large-v3-turbo) for wake verification and as fallback | in the daemon / `whisper-server` |
| Talker | Qwen3-4B (Ollama, stays loaded 24 h) answers chat and status questions | Ollama on 127.0.0.1:11434 |
| Voice | Kokoro-82M, British male `bm_lewis`, spoken sentence by sentence | `l4_controller/say_feedback.py` |
| Hub identity | agent `jarvis-mini` (kind `voice`, tier local) | Keychain item `agent-hub-jarvis` |

## 2. Start, stop, status
```
launchctl list com.jarvis.l1wakeword                 # PID present and LastExitStatus 0 = running
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.jarvis.l1wakeword.plist      # stop
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jarvis.l1wakeword.plist    # start
```
Do a bootout then a bootstrap to reload after a code or env change (`kickstart` does NOT reread the env file). The plist has `ProcessType=Interactive` and `KeepAlive`: it comes back after a crash and after login.
Install on a new Mac (the MacBook later): `cd ~/dev/jarvis && ./install.sh --dry-run`, then `./install.sh --machine <name> --input-device <mic>`. It installs but does not load the daemon; load it yourself once you are at the Mac (no unattended microphone capture).

## 3. Talking to it
- **Push-to-talk:** hold **right Option**, speak, let go. Release ends your turn at once. Pressing also stops whatever Jarvis is saying. Change the key with `JARVIS_PTT_KEY` (`right_option`, `right_command`, `right_control`, `fn`, `f13`-`f19`, `code:N`, `off`).
- **Wake word:** say "Hey Jarvis", then your request; a pause ends it.
- Expect the first sound about 0.5 to 0.75 s after you let go (measured with the real models and a recorded clip).
- Not by voice, ever: `/clear`, `/model`, `/config`.

## 4. One-time macOS permissions (you, at the Mac)
1. **Microphone:** asked on first load.
2. **Input Monitoring (for push-to-talk):** System Settings, Privacy & Security, Input Monitoring: allow the Python path that the daemon prints at start (`macOS refused the event tap ... (<path>)` in `~/dev/jarvis/l1_wakeword/logs/wakeword.log`). Then bootout and bootstrap (section 2). Without it the wake word still works.

## 5. Settings (files, not the plist)
- `~/.jarvis/machine.env`: written by `install.sh`. Holds `JARVIS_MACHINE` and `JARVIS_INPUT_DEVICE`.
- `~/.jarvis/machine.local.env`: yours. `install.sh` never touches it. Put overrides here.
- **Mute:** `JARVIS_MUTE=1` in `machine.local.env`, then reload (section 2). Muted Jarvis still logs what it would say (`~/.jarvis/say_log.jsonl`, field `muted`). Remove the line and reload to hear it again.
- **Microphone:** `JARVIS_INPUT_DEVICE` is a name (substring such as `T59`) or an index; empty = system default. List inputs: `l1_wakeword/.venv/bin/python -c "import sounddevice as s; print(s.query_devices())"`.
- Others: `JARVIS_TALKER=ollama|concierge|off`, `JARVIS_STT=whisper` (skip Parakeet), `JARVIS_TTS_FIRST_CHUNK_CHARS` (0 = off), `JARVIS_INBOUND=off`, `JARVIS_QUIET_HOURS="23:00-07:00"` or `off`.

## 6. What it may do (action policy)
Every spoken action is checked before it runs. Three outcomes:
- **ALLOW:** open an app by name; read-only commands only (`ls`, `pwd`, `date`, `uptime`, `whoami`, `hostname`, `df`, `git status/log/diff/show/branch/remote`, `tmux ls`, `ollama list/ps`; `git` never with `-c`, `--config`, `-C`, `--exec-path` or `--output`); typing into a tmux agent session; cua clicks (it reads each step).
- **CONFIRM:** anything else it can run. It reads the FULL command back and waits for you to say "confirm" (or "cancel"). One use, 30 seconds. "Yes" alone is not a confirm.
- **DENY** (cannot be confirmed): `rm`, `kill`, `launchctl`, `security`, `osascript`, `sudo`, `ssh`, `chmod`, disk, power and network tools, shells and interpreters (`bash`, `python`, `node` ...), `find -delete/-exec`, `rsync --delete`, `sed -i`, commands over 200 characters. The deny words are checked in EVERY word of the command, so `env rm`, `xargs rm` and `sh -c` are refused too. It says why.
- Everything else it can run (for example `touch`, `mkdir`, `git commit`) is CONFIRM.
- It never answers a permission, approval, deletion, credential, billing or production prompt for you.
- It never types into a terminal by cua (use "tell the <name> session ..." which goes through tmux).

## 7. Hub identity `jarvis-mini`
- **You to agents:** "ask spectre to check the build" / "tell the librarian ..." DMs that agent as `jarvis-mini`, then reads the replies aloud as `"<agent> says: ..."`. Replies are data: they are never run as a command.
- **Agents to you (inbound):** a DM or `@jarvis-mini` is read aloud as `"<sender> says: <first 200 characters>"`, behind whatever Jarvis is saying. Limits: 1 per 20 s per sender, 10 per 10 min in total (extra ones are held and summed up later). **Quiet hours 23:00-07:00:** nothing is spoken; at 07:00 one summary ("While you were away: 3 messages, 2 from spectre ..."). While you are talking or holding the key, announcements wait until the turn ends. `JARVIS_MUTE` silences them too.
- Nothing a message says can run, click, type, confirm or be forwarded. Tested: `l4_controller/hub_injection_redteam.py` (21 cases + 2 positive controls).
- Token: Keychain item `agent-hub-jarvis`, account `jarvis-mini`. Rotate it like any hub token (`scripts/prod.sh hub token rotate jarvis-mini` in agent-infra) and `security add-generic-password -U -a jarvis-mini -s agent-hub-jarvis -w <token>`. State file for inbound: `l4_controller/logs/hub_inbound_state.json` (counts and a cursor, no message text).

## 8. Checks
```
cd ~/dev/jarvis && ops/smoke.sh                       # silent: synthesized speech through wake, STT, Kokoro; PASS or FAIL
l4_controller/.venv/bin/python l4_controller/hub_injection_redteam.py   # hub-path red-team, expect PASS 21 / FAIL 0
l4_controller/.venv/bin/python l4_controller/hub_inbound_canary.py      # inbound listener
l4_controller/.venv/bin/python l4_controller/actions_canary.py          # action policy
l1_wakeword/.venv/bin/python l1_wakeword/ptt_canary.py                  # push-to-talk
l1_wakeword/.venv/bin/python l1_wakeword/ptt_latency_probe.py /tmp/some16k.wav   # release -> first audio, playback faked
```
Every canary prints `all N checks passed`. `pane_state_canary` drives a real Claude Code and can hang: skip it.

## 9. Logs
- `~/dev/jarvis/l1_wakeword/logs/wakeword.log` and `wakeword.error.log` (daemon, console lines).
- `~/.jarvis/say_log.jsonl` (everything it said, with `muted`), `~/.jarvis/latency_log.jsonl` (stage timings, `kokoro_tts_first_audio`, `hub_inbound_*` events), `~/.jarvis/smoke.log`.

## 10. Troubleshooting
| Symptom | Cause / fix |
|---|---|
| Log says `waiting for the microphone: JARVIS_INPUT_DEVICE='T59' matches no input device` | The USB mic is not visible to macOS. Replug it. The daemon picks it up within about 30 s. Check the name with the `sounddevice` line in section 5. |
| Nothing spoken but the log shows replies | `JARVIS_MUTE=1`. See section 5. |
| Holding right Option does nothing; log says `macOS refused the event tap` | Input Monitoring not granted (section 4). |
| Voice has a 3 s lag whatever the length | Kokoro is running under background priority (`taskpolicy -b`, a process not started by launchd). The warm-up line says `SLOW ... background QoS`. Start it through the LaunchAgent (it has `ProcessType=Interactive`). |
| "I don't know that agent" | `jarvis-mini` token missing or revoked: `launchctl` log shows `hub_dm status=401`. Fix the Keychain item (section 7). |
| Daemon keeps restarting | `tail ~/dev/jarvis/l1_wakeword/logs/wakeword.error.log`; run `ops/smoke.sh`. A crash loop shows as `LastExitStatus` non-zero in `launchctl list`. |
