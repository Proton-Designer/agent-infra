#!/usr/bin/env bash
# Install the Agent Hub services of a LINUX host as systemd user units: hub-node, team-supervisor and the limit of uv's cache.
#   integrations/systemd/install-units.sh <machine> <hub-url>      e.g.  workbench https://hub.example.ts.net:8443
#   integrations/systemd/install-units.sh --uninstall              (teams' tmux sessions are left running)
# May run again: a unit that did not change and runs is left alone. They start from this checkout's own .venv; a service whose token
# file is missing is installed but not started, and the lines to store the token are printed (never the token).
# uv's cache belongs to everything on the computer, and its limit can empty it: so the limit is set by itself (5 GB) only where
# setup-linux.sh installed uv. Elsewhere UV_CACHE_MAX_GB=<number> asks for it, UV_CACHE_MAX_GB=off takes it away; else it stays as it is.
# Env overrides (tests): VENV_PYTHON, SYSTEMCTL, UNIT_DIR, CLAUDE_BIN, TMUX_BIN, UV_BIN, RESOLVER_SHELL.
set -euo pipefail
SYSTEMCTL="${SYSTEMCTL:-systemctl}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
UNIT_DIR="${UNIT_DIR:-$HOME/.config/systemd/user}"
NODE=agent-infra-hub-node.service SUP=agent-infra-team-supervisor.service CACHE=agent-infra-uv-cache
die() { echo "$*" >&2; exit 1; }
ctl() { "$SYSTEMCTL" --user "$@"; }
# a shell without a login session (sudo -u, ssh with a command) does not know where the user's systemd listens
if [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -d "/run/user/$(id -u)" ]; then export XDG_RUNTIME_DIR="/run/user/$(id -u)"; fi

if [ "${1:-}" = "--uninstall" ]; then
  for u in "$NODE" "$SUP" "$CACHE.timer"; do ctl disable --now "$u" 2>/dev/null || true; done
  rm -f "$UNIT_DIR/$NODE" "$UNIT_DIR/$SUP" "$UNIT_DIR/$CACHE.service" "$UNIT_DIR/$CACHE.timer"
  ctl daemon-reload
  echo "removed the Agent Hub units (team tmux sessions are left running)"
  exit 0
fi

[ "$#" -eq 2 ] || die "usage: $0 <machine> <hub-url>  |  --uninstall"
MACHINE="$1" HUB_URL="$2" CACHE_GB="${UV_CACHE_MAX_GB:-}"
if [ -z "$CACHE_GB" ]; then
  CACHE_GB="$(sed -n 's/^Environment=UV_CACHE_MAX_GB=//p' "$UNIT_DIR/$CACHE.service" 2>/dev/null || true)"
  if [ -z "$CACHE_GB" ]; then CACHE_GB=off; [ ! -e "$HOME/.local/state/agent-hub/uv-from-setup" ] || CACHE_GB=5; fi
fi
[[ "$MACHINE" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || die "machine must be like 'workbench'"
[[ "$HUB_URL" =~ ^https?://[A-Za-z0-9._:/-]+$ ]] || die "hub-url has characters that are not allowed"
[[ "$CACHE_GB" =~ ^([1-9][0-9]{0,2}|off)$ ]] || die "UV_CACHE_MAX_GB must be a whole number, or off"
for p in "$REPO" "$HOME"; do [[ "$p" =~ ^/[A-Za-z0-9._/@+-]+$ ]] || die "$p: a path with a blank or a special character cannot go into a unit"; done
[ "$(id -u)" != 0 ] || die "run this as the user the agents run as, not as root"
[ -x "${VENV_PYTHON:-$REPO/.venv/bin/python}" ] || die "no $REPO/.venv yet: run  uv sync --frozen --no-dev  there first"

RESOLVER_SHELL="${RESOLVER_SHELL:-bash -lc}"
# shellcheck source=../launchd/lib.sh
. "$REPO/integrations/launchd/lib.sh"
# shellcheck source=../launchd/resolve-bin.sh
. "$REPO/integrations/launchd/resolve-bin.sh"
UV="$(resolve_bin uv)" || die "uv not found"
TMUX_PATH="$(resolve_bin tmux)" || die "tmux not found: sudo apt install tmux"
CLAUDE="$(resolve_bin claude)" || die "claude not found: install Claude Code first (https://code.claude.com/docs/en/setup), or set CLAUDE_BIN=/absolute/path/to/claude"
UPATH="$REPO/.venv/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
for b in "$CLAUDE" "$TMUX_PATH" "$UV"; do
  case ":$UPATH:" in *":$(dirname "$b"):"*) ;; *) UPATH="$UPATH:$(dirname "$b")" ;; esac
done

mkdir -p "$UNIT_DIR"
changed=""
units=("$NODE" "$SUP")
if [ "$CACHE_GB" != off ]; then units+=("$CACHE.service" "$CACHE.timer")
elif [ -e "$UNIT_DIR/$CACHE.timer" ]; then
  ctl disable --now "$CACHE.timer" 2>/dev/null || true
  rm -f "$UNIT_DIR/$CACHE.service" "$UNIT_DIR/$CACHE.timer"
  changed=" $CACHE (removed)"
fi
for f in "${units[@]}"; do
  new="$(mktemp "$UNIT_DIR/.$f.XXXXXX")"
  sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__MACHINE__|$MACHINE|g" -e "s|__HUB_URL__|$HUB_URL|g" -e "s|__UV__|$UV|g" \
      -e "s|__CLAUDE__|$CLAUDE|g" -e "s|__TMUX__|$TMUX_PATH|g" -e "s|__PATH__|$UPATH|g" -e "s|__CACHE_GB__|$CACHE_GB|g" "$HERE/$f" >"$new"
  chmod 644 "$new"
  if cmp -s "$new" "$UNIT_DIR/$f"; then rm -f "$new"; else mv -f "$new" "$UNIT_DIR/$f"; changed="$changed $f"; fi
done
echo "units in $UNIT_DIR:${changed:- nothing changed}"
ctl daemon-reload
if [ "$CACHE_GB" != off ]; then ctl enable --now "$CACHE.timer"; echo "uv's cache is kept under $CACHE_GB GB"
else echo "uv's cache is left alone. To keep it small (over the limit it is pruned, then emptied), run this again with UV_CACHE_MAX_GB=5"; fi

private_folder() { mkdir -p "$1"; chmod 700 "$1"; }
private_folder "$HOME/.local/state/agent-hub"
private_folder "$HOME/.local/state/agent-teams"
private_folder "$HOME/.local/state/agent-teams/tokens"
start() { # unit  token-file  hub-command
  local unit="$1" token="$2" make="$3"
  ctl enable "$unit"
  if [ ! -s "$token" ]; then
    echo "NEEDS YOU: $unit is installed but not started, its token is missing. On the hub's machine run:"
    echo "    $make"
    echo "  It prints a token once. Here, paste it at the hidden prompt, then run this script again:"
    echo "    ( umask 077; read -r -s -p 'token: ' T && printf '%s\\n' \"\$T\" > '$token' )"
    return 0
  fi
  if [ "$(file_mode "$token")" != 600 ]; then echo "NEEDS YOU: $token must be yours alone: chmod 600 '$token'"; return 0; fi
  case " $changed " in
    *" $unit "*) ctl restart "$unit"; echo "started $unit" ;;
    *) ctl start "$unit"; echo "running $unit" ;;  # one that runs is not touched
  esac
}
start "$NODE" "$HOME/.local/state/agent-hub/node.token" \
  "scripts/prod.sh hub agent create node-$MACHINE --kind sdk_worker --machine $MACHINE --scopes hub:read"
start "$SUP" "$HOME/.local/state/agent-teams/tokens/team-provisioner" \
  "scripts/prod.sh hub agent create team-provisioner-$MACHINE --kind claude_code --tier local --machine $MACHINE --scopes hub:read,hub:send,hub:teams,hub:directives,hub:provision"
echo "logs: journalctl --user -u $NODE -u $SUP"
