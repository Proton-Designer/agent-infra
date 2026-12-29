# Runbook: the hub and its keys under their own macOS user

**Status: a plan, not yet done and not yet tried on a Mac.** Steps marked **[I]** rest on how macOS is documented to work and must be proved on the Mini before anything is deleted. No installer was changed for this. Everything here needs `sudo`, so it is Ayman's to run (with the lead); no agent may run it.

**Why.** Today the hub runs as Ayman's own user. Every agent with a shell runs as that user too, so it can open `hub.db` (every message, all token hashes), write to it, and ask the Keychain for any item. File modes 0600/0700 do not help: they keep out other users, not the same one. Marks, speakers and taps (`hub/trust`) hold only against agents that use the hub, not against one that edits its database.

**What it gives.** An agent's shell can no longer open the database, its WAL, its backups, the hub's own Keychain items, or change the code the hub runs.
**What it does not give.** The agents' own hub tokens stay in Ayman's Keychain, and agents of the same user can still read each other's. Anyone who can become root can read everything: see step 1.

## 0. What has to change in the code first (lead)
Without these four the move either breaks something or leaves a door open.
1. **`gh`.** `hub/delivery/wake.py` (`gh_cli_token`) runs `/opt/homebrew/bin/gh` if it exists. Homebrew's folder belongs to Ayman, so an agent could replace that program and the hub would run it as the hub user. It needs a setting that skips `gh` and goes straight to the Keychain item `agent-hub-github`.
2. **`scripts/prod.sh` and `integrations/launchd/lib.sh`** know only `gui/$(id -u)`, one user and one data folder. `hub` and `backup` must leave `UNITS`/`SERVICES` there (else the next `deploy` or `install` writes `com.agent-infra.hub.plist` into Ayman's LaunchAgents again, fails its check because the database is gone, and rolls back). A second path is needed that deploys the hub with the steps below.
3. **A template `integrations/launchd/prod/hub-daemon.plist.tmpl`** (step 5 shows the result) and the same for `backup`, rendered by `ops/render.py` with the hub user's name, home, uv and PATH.
4. **Whatever opens `hub.db` directly as Ayman** has to go through the hub's API or run with `sudo -u _agenthub`: `ops/services.py` (`prod.sh status`), `scripts/dod_check.py`, `scripts/selftest.sh`, `scripts/drill_backup.py`, `scripts/staging-smoke.sh`, `scripts/final-proof.sh`, `scripts/demo_resume.py`, `prod.sh hub`, `backup` and `restore-check`. Until then those checks report the hub's database as unreadable. That is the isolation working.

Also know before you start:
- The hub reads git in the teams' folders (`hub/teams/truth.py`, `approval.py`) and a few files under `~` (`HUB_LIBRARIAN_USAGE_FILE`, `HUB_LIBRARIAN_GATE_LOG`, the heartbeat alerts, installed plists). It will not reach them: those pipeline and status rows go to "unknown". Do not open Ayman's home to the hub user to fix that.
- The hub's public-exposure check calls `~/.local/bin/ts`, which it will not have: a failed check raises an alert. Set `HUB_EXPOSURE_CHECK_INTERVAL_S=0` in the hub's `prod.env`; the daily self-test, which stays with Ayman's user, runs the same check (`funnel-exposure`).

## 1. Before (15 minutes, nothing changes yet)
```
# as Ayman, in a terminal no agent uses
export OLD="$HOME/Library/Application Support/agent-infra"
export HUBHOME=/var/agent-hub NEW=/var/agent-hub/data
sudo -k; sudo -n true && echo "STOP: sudo works without a password"     # must print an error, not STOP
sudo grep -rn NOPASSWD /etc/sudoers /etc/sudoers.d                       # must print nothing
dscl . -list /Users UniqueID | awk '$2==350'; dscl . -list /Groups PrimaryGroupID | awk '$2==350'   # both empty, else pick another number 200-400
scripts/prod.sh status && scripts/prod.sh backup
python3 scripts/check_key_isolation.py; echo "exit $?"                   # exit 1 today: this is what we are closing
security list-keychains
```
If sudo works without a password for Ayman, an agent is root whenever it likes and the rest of this page is worth nothing. Fix that first.

List the hub's Keychain items: `agent-hub-github`, `agent-hub-email-ring`, and every name in `HUB_WAKE_SECRET_ITEMS` (`prod.env`). Have their values at hand from 1Password.

## 2. The user
```
sudo dseditgroup -o create -i 350 _agenthub
sudo sysadminctl -addUser _agenthub -fullName "Agent Hub" -UID 350 -GID 350 -shell /usr/bin/false -home "$HUBHOME" -roleAccount    # [I]
sudo mkdir -p "$HUBHOME"
sudo chown _agenthub:_agenthub "$HUBHOME" && sudo chmod 700 "$HUBHOME"
id _agenthub                      # no admin, no wheel, no staff
sudo -u _agenthub ls "$HOME"      # must fail, else: chmod 700 "$HOME" (the hub has no business there either)
```
Everything of the hub lives under `$HUBHOME`, which nobody else can enter: `data/` (as today: `hub/`, `backups/hub/`, `secrets/`, `prod.env`, `deploy/`), `logs/`, `bin/`, `Library/Keychains/`.

## 3. Its own code, uv and Python
The hub user must run nothing that Ayman's user can write: not the dev tree, not today's deploy folder, not Homebrew.
```
as_hub() { ( cd / && sudo -u _agenthub env -i HOME="$HUBHOME" USER=_agenthub PATH="$HUBHOME/bin:/usr/bin:/bin" \
  UV_PYTHON_PREFERENCE=only-managed AGENT_INFRA_DATA="$NEW" AGENT_INFRA_LOGS="$HUBHOME/logs" AGENT_INFRA_UV="$HUBHOME/bin/uv" "$@" ); }
as_hub /bin/mkdir -p -m 700 "$HUBHOME/bin" "$HUBHOME/logs" "$NEW" "$NEW/hub" "$NEW/backups" "$NEW/backups/hub" "$NEW/secrets" "$NEW/deploy"
sudo install -o root -g wheel -m 755 "$(command -v uv)" "$HUBHOME/bin/uv"
SHA="$(git rev-parse main)"; git log -1 "$SHA"                             # the reviewed commit, read it
git archive "$SHA" | as_hub /usr/bin/tar -x -C "$NEW/deploy"
as_hub "$HUBHOME/bin/uv" python install 3.12
as_hub "$HUBHOME/bin/uv" sync --frozen --no-dev --project "$NEW/deploy"
as_hub "$NEW/deploy/.venv/bin/python" -c 'import sys; print(sys.base_prefix)'   # under /var/agent-hub, never /opt/homebrew
```
A later deploy is the same `git archive` into a new folder beside it, `uv sync`, stop, swap the folder, start.

## 4. The database and the secrets (the hub is down from here to step 6, about 5 minutes)
```
launchctl bootout gui/$(id -u)/com.agent-infra.hub
launchctl bootout gui/$(id -u)/com.agent-infra.backup
lsof "$OLD/hub/hub.db"                                                    # must print nothing
sqlite3 "$OLD/hub/hub.db" 'PRAGMA wal_checkpoint(TRUNCATE);'              # 0|0|0
sudo cp -R "$OLD/hub/." "$NEW/hub/"                                       # the attachments are in there too
sudo cp -R "$OLD/backups/hub/." "$NEW/backups/hub/"
sudo cp "$OLD/prod.env" "$NEW/prod.env"
sudo cp "$OLD/secrets/brain_service_token" "$NEW/secrets/"                # and each slack_* file the hub uses
sudo chown -R _agenthub:_agenthub "$NEW"
sudo find "$NEW/hub" "$NEW/backups" "$NEW/secrets" -type d -exec chmod 700 {} +
sudo find "$NEW/hub" "$NEW/backups" "$NEW/secrets" "$NEW/prod.env" -type f -exec chmod 600 {} +
hub_ops() { as_hub PYTHONPATH="$NEW/deploy" "$NEW/deploy/.venv/bin/python" -m ops "$@"; }
hub_ops restore-check "$NEW/hub/hub.db"                                   # integrity ok, plausible rows
```

In the new `prod.env` (`sudo -u _agenthub nano "$NEW/prod.env"`): every path that starts with `~` or `/Users/` must point under `$HUBHOME` (`HUB_GMAIL_TOKEN_FILE`, `HUB_SLACK_*_FILE`: copy those files the same way, 0600), and `HUB_EXPOSURE_CHECK_INTERVAL_S=0`. `brain-mcp` and the indexer stay with Ayman's user and keep their own `prod.env` and secrets.

**Keychain [I].** The hub asks with `security find-generic-password -s <item> -w`, which searches the user's own keychains. A user that never logs in has none and nothing unlocks one, so it gets its own, unlocked at start from a file only it can read. In `security -i` the password goes through a pipe: on the command line every user could see it in `ps`.
```
as_hub /bin/sh -c 'umask 077; mkdir -p ~/Library/Keychains; /usr/bin/openssl rand -hex 32 > ~/data/secrets/keychain_password'
sudo tee "$HUBHOME/bin/hub-start" >/dev/null <<'EOF'
#!/bin/sh
# Unlock the hub's own keychain, then become the hub. Started by launchd as _agenthub.
set -eu
KC="$HOME/Library/Keychains/hub.keychain-db"
printf 'unlock-keychain -p "%s" "%s"\n' "$(cat "$AGENT_INFRA_DATA/secrets/keychain_password")" "$KC" | /usr/bin/security -i
exec "$AGENT_INFRA_UV" run --frozen --no-dev python -m ops run hub
EOF
sudo chown root:wheel "$HUBHOME/bin/hub-start"; sudo chmod 755 "$HUBHOME/bin/hub-start"
as_hub /bin/sh -c 'KC=~/Library/Keychains/hub.keychain-db; P="$(cat ~/data/secrets/keychain_password)"
  printf "create-keychain -p \"%s\" \"%s\"\nunlock-keychain -p \"%s\" \"%s\"\n" "$P" "$KC" "$P" "$KC" | /usr/bin/security -i
  /usr/bin/security set-keychain-settings "$KC"; /usr/bin/security list-keychains -d user -s "$KC"; /usr/bin/security default-keychain -d user -s "$KC"'
# once per item of step 1; -w last makes it ask, so the value is in no history
as_hub /usr/bin/security add-generic-password -a mini -s agent-hub-github -w
as_hub /usr/bin/security find-generic-password -s agent-hub-github        # found (do not add -w: it would print the value)
```

## 5. launchd: a LaunchDaemon in place of the LaunchAgent
A LaunchAgent belongs to a logged-in user; this user never logs in. So: `/Library/LaunchDaemons/com.agent-infra.hub.plist`, owner `root:wheel`, mode 0644, with `UserName`. Compared with `integrations/launchd/prod/service.plist.tmpl` only `UserName`, `GroupName`, `Umask`, the program and the paths differ. It has no secret in it.
```
sudo tee /Library/LaunchDaemons/com.agent-infra.hub.plist >/dev/null <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.agent-infra.hub</string>
  <key>UserName</key><string>_agenthub</string>
  <key>GroupName</key><string>_agenthub</string>
  <key>Umask</key><integer>63</integer>
  <key>ProgramArguments</key><array><string>/var/agent-hub/bin/hub-start</string></array>
  <key>WorkingDirectory</key><string>/var/agent-hub/data/deploy</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key><string>/var/agent-hub</string>
    <key>USER</key><string>_agenthub</string>
    <key>PATH</key><string>/var/agent-hub/bin:/usr/bin:/bin</string>
    <key>UV_PYTHON_PREFERENCE</key><string>only-managed</string>
    <key>AGENT_INFRA_DATA</key><string>/var/agent-hub/data</string>
    <key>AGENT_INFRA_LOGS</key><string>/var/agent-hub/logs</string>
    <key>AGENT_INFRA_UV</key><string>/var/agent-hub/bin/uv</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>/var/agent-hub/logs/hub.log</string>
  <key>StandardErrorPath</key><string>/var/agent-hub/logs/hub.err.log</string>
</dict>
</plist>
EOF
sudo chown root:wheel /Library/LaunchDaemons/com.agent-infra.hub.plist; sudo chmod 644 /Library/LaunchDaemons/com.agent-infra.hub.plist
plutil -lint /Library/LaunchDaemons/com.agent-infra.hub.plist
```
(63 is umask 077.) The nightly backup is the same file with label `com.agent-infra.backup`, `ProgramArguments` = `/var/agent-hub/bin/uv run --frozen --no-dev python -m ops backup` (one string each), no `RunAtLoad`/`KeepAlive`/`ThrottleInterval`, and the `StartCalendarInterval` of `backup.plist.tmpl`.

## 6. Start and test
```
mkdir -p "$HOME/old-hub-plists" && mv "$HOME"/Library/LaunchAgents/com.agent-infra.{hub,backup}.plist "$HOME/old-hub-plists/"   # or both start at the next login
sudo launchctl bootstrap system /Library/LaunchDaemons/com.agent-infra.hub.plist
sudo launchctl bootstrap system /Library/LaunchDaemons/com.agent-infra.backup.plist
curl -fsS http://127.0.0.1:8700/healthz                                    # same address and port: no client changes
sudo launchctl print system/com.agent-infra.hub | grep -E 'state|pid|username'
sudo lsof -nP -iTCP:8700 -sTCP:LISTEN                                      # user _agenthub, 127.0.0.1 only
sudo launchctl kickstart system/com.agent-infra.backup && sudo ls -l "$NEW/backups/hub" | tail -1
```
Then, **as the user the agents run as** (best from inside an agent's own shell). All must hold:

| Command | Must give |
|---|---|
| `python3 scripts/check_key_isolation.py --data /var/agent-hub/data` | `isolated`, exit 0 |
| `sudo -u _agenthub /usr/bin/python3 /var/agent-hub/data/deploy/scripts/check_key_isolation.py --data /var/agent-hub/data` (Ayman types his password) | exit 1: the check can see the files, so the line above means something. A mistyped folder also reads as closed |
| `ls /var/agent-hub` | Permission denied |
| `security find-generic-password -s agent-hub-github` | could not be found (after step 7) |
| `touch /Library/LaunchDaemons/x` and `launchctl bootout system/com.agent-infra.hub` | both refused |
| a DM between two agents, a wake with a Keychain item, a file attached to a message | work as before |

Restart the Mini once, unlock it, and run the table again: the keychain must unlock by itself. The daemon starts without Ayman logging in; Neo4j and the brain still wait for his login.

## 7. Close the old doors (only after a day without trouble)
The move protects nothing while these are left:
1. **The owner's token.** `agent-infra-hub-admin` and `agent-hub-admin` in Ayman's login Keychain: with one of them any agent *is* Ayman to the hub and can answer a tap. Rotate it (`hub_ops hub token rotate ayman`), keep the new one in 1Password only, delete both items. `scripts/agent_portfolios.py` and the demo scripts then need it passed in by hand. A console session cookie in Ayman's browser is good for up to 12 h and lies in a file of his user: sign out of the console on the Mini, use it from another device.
2. The hub's own items: `security delete-generic-password -s agent-hub-github`, the same for `agent-hub-email-ring` and each wake secret. Then make new values where they were issued: every agent could read the old ones until today.
3. The old database: `"$OLD/hub"`, `"$OLD/backups/hub"`, `"$OLD/secrets"` files only the hub used, any `hub.db.bad`, staging and drill copies. Move them to an encrypted disk that is not plugged in, then `python3 scripts/check_key_isolation.py` (the old folder) must exit 2. Time Machine has old copies that Ayman's user can open: exclude or delete them.

Day to day afterwards: restart with `sudo launchctl bootout system/com.agent-infra.hub`, wait until `sudo lsof -nP -iTCP:8700 -sTCP:LISTEN` prints nothing, then `sudo launchctl bootstrap system /Library/LaunchDaemons/com.agent-infra.hub.plist` (never `kickstart -k`: production.md says why); logs with `sudo tail -f /var/agent-hub/logs/hub.log`, the admin CLI with `hub_ops hub ...`.

## Going back
Possible at any time; messages sent since the move are kept because the newer database is copied back.
```
sudo launchctl bootout system/com.agent-infra.hub; sudo launchctl bootout system/com.agent-infra.backup
sudo mv /Library/LaunchDaemons/com.agent-infra.{hub,backup}.plist "$HUBHOME/"
sudo sqlite3 "$NEW/hub/hub.db" 'PRAGMA wal_checkpoint(TRUNCATE);'
[ -d "$OLD/hub" ] && mv "$OLD/hub" "$OLD/hub.before-return"
sudo cp -R "$NEW/hub" "$OLD/hub" && sudo chown -R "$(id -un):staff" "$OLD/hub" && chmod 700 "$OLD/hub" && chmod 600 "$OLD/hub/hub.db"
mv "$HOME"/old-hub-plists/com.agent-infra.{hub,backup}.plist "$HOME/Library/LaunchAgents/"
scripts/prod.sh restart hub
launchctl bootstrap gui/$(id -u) "$HOME/Library/LaunchAgents/com.agent-infra.backup.plist"
scripts/prod.sh status
```
Put the hub's Keychain items back into the login Keychain (`security add-generic-password -a mini -s <item> -w`) and the `secrets/` files if step 7 removed them, and bring `hub` and `backup` back into `prod.sh`. Leave `/var/agent-hub` and the user in place until the next backup has run; then `sudo sysadminctl -deleteUser _agenthub` and remove the folder.
