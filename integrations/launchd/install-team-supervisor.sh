#!/usr/bin/env bash
# Install the team-supervisor LaunchAgent on THIS machine (TASK-151).
#   integrations/launchd/install-team-supervisor.sh [<machine> [hub-url]]     default: mini http://127.0.0.1:8700
#   integrations/launchd/install-team-supervisor.sh --uninstall               remove the LaunchAgent (teams' tmux sessions keep running)
# Needs the `team-provisioner` identity's token in the Keychain (item agent-hub-team, account team-provisioner; scopes admin +
# hub:teams + hub:directives, tier owner because `admin` is owner-tier only; NEVER given to team members). Without it the plist is rendered but NOT loaded and the exact commands are printed.
# Env overrides (tests): LAUNCHCTL, SECURITY, UV_BIN, LAUNCH_AGENTS_DIR.
set -euo pipefail
LABEL=com.agent-infra.team-supervisor
LAUNCHCTL="${LAUNCHCTL:-launchctl}"
SECURITY="${SECURITY:-security}"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
DEST="${LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}/$LABEL.plist"
# shellcheck source=lib.sh
. "$REPO/integrations/launchd/lib.sh"

if [ "${1:-}" = "--uninstall" ]; then
  "$LAUNCHCTL" bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$DEST"
  echo "removed $LABEL (team tmux sessions are left running)"
  exit 0
fi

MACHINE="${1:-mini}"
HUB_URL="${2:-http://127.0.0.1:8700}"
[[ "$MACHINE" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || { echo "machine must be like 'mini'" >&2; exit 1; }
[[ "$HUB_URL" =~ ^https?://[A-Za-z0-9._:/-]+$ ]] || { echo "hub-url has characters that are not allowed" >&2; exit 1; }
# shellcheck source=resolve-bin.sh
. "$REPO/integrations/launchd/resolve-bin.sh"
UV="${UV_BIN:-$(resolve_bin uv)}" || { echo "uv not found" >&2; exit 1; }
resolve_bin tmux >/dev/null || { echo "tmux not found: brew install tmux" >&2; exit 1; }
resolve_bin claude >/dev/null || { echo "claude not found: install Claude Code first" >&2; exit 1; }
LPATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

mkdir -p "$HOME/Library/Logs/agent-infra" "$(dirname "$DEST")"
sed -e "s#__REPO__#$REPO#g" -e "s#__HOME__#$HOME#g" -e "s#__MACHINE__#$MACHINE#g" -e "s#__HUB_URL__#$HUB_URL#g" \
    -e "s#__PATH__#$LPATH#g" -e "s#__UV__#$UV#g" "$REPO/integrations/launchd/$LABEL.plist" >"$DEST"
plutil -lint "$DEST" >/dev/null
echo "rendered $DEST"

if ! "$SECURITY" find-generic-password -a team-provisioner -s agent-hub-team >/dev/null 2>&1; then
  echo "NOT loading the supervisor: Keychain item agent-hub-team (account 'team-provisioner') is missing. On this Mac:"
  echo "    scripts/prod.sh hub agent create team-provisioner --kind claude_code --tier owner --machine $MACHINE \\"
  echo "        --scopes admin,hub:read,hub:send,hub:teams,hub:directives"
  echo "  it prints a token ONCE; store it (hidden prompt, nothing on a command line):"
  echo "    read -r -s -p 'token: ' T; echo; printf 'add-generic-password -U -a team-provisioner -s agent-hub-team -w %s\\n' \"\$T\" | security -i; unset T"
  echo "  then rerun this installer."
  exit 0
fi
launchd_reload "$LABEL" "$DEST"
echo "loaded $LABEL"
