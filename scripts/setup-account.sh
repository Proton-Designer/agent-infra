#!/usr/bin/env bash
# A second Claude account on this machine (ADR 0009, decision 3): its own config folder, set up like the first one, with the Agent
# Hub plugin. Idempotent; prints no secrets, signs in nowhere. The first account's folder (~/.claude) is only read.
#   scripts/setup-account.sh [--dir ~/.claude-b] [--terminal] [--dry-run]
# --terminal: `claude` typed in Apple's Terminal app uses this account from now on (a marked block in ~/.zshrc). Ghostty, tmux and
#   every running agent keep the first one: Claude Code picks the account by CLAUDE_CONFIG_DIR, and only that one command gets it.
#   It is never exported to the shell: a tmux server started there would hand it to every agent in it.
# Sign in afterwards: open Terminal, run `claude`, then /login. Undo: delete the marked block; the folder may stay.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
MAIN="$HOME/.claude" DIR="$HOME/.claude-b" TERMINAL=0 DRY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --dir) DIR="${2:?--dir needs a folder}"; shift 2 ;;
    --terminal) TERMINAL=1; shift ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ "$DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] || { echo "the folder must be a full path of plain characters" >&2; exit 2; }
case "$DIR/" in */../*) echo "the folder must be named without .." >&2; exit 2 ;; esac   # x/.. may not exist yet, and mkdir -p would make it
# compared as folders, not as text: //, .., another case or a link can all name the first one
up="$DIR"
while [ "$up" != / ]; do
  if [ "$up" -ef "$MAIN" ]; then echo "$DIR is in the first account's folder" >&2; exit 2; fi
  up="$(dirname "$up")"
done
command -v jq >/dev/null || { echo "jq is needed" >&2; exit 1; }
if [ "$DRY" = 1 ]; then echo "[dry-run] would set up $DIR like $MAIN$([ "$TERMINAL" = 1 ] && echo ' and point the Terminal app at it')"; exit 0; fi

mkdir -p "$DIR/skills" "$DIR/themes"; chmod 700 "$DIR"
# shared, so an improvement reaches both accounts
for kind in skills themes; do
  for p in "$MAIN/$kind"/*; do
    n="$(basename "$p")"
    [ -e "$p" ] && [ "$n" != synced ] || continue   # synced = the account's own, from claude.ai
    [ -e "$DIR/$kind/$n" ] || [ -L "$DIR/$kind/$n" ] || { ln -s "$p" "$DIR/$kind/$n"; echo "linked  $kind/$n"; }
  done
done
# the status line writes usage figures beside itself: each account needs its own, or one would overwrite the other's
for f in statusline.sh statusline-with-usage.sh; do
  [ -f "$MAIN/$f" ] || continue
  sed "s#~/\.claude/statusline#$DIR/statusline#g" "$MAIN/$f" >"$DIR/$f.new"; chmod 755 "$DIR/$f.new"; mv -f "$DIR/$f.new" "$DIR/$f"
done
# Settings: the first account's, once. Left out: consents he gives himself (modes, prompts, allow rules), and what could bill or
# run something else (env, apiKeyHelper, hooks).
# Denied: the hub's claude.ai connectors. They would make a session here act as the cloud chat they belong to; the plugin gives it its own name.
if [ ! -s "$DIR/settings.json" ]; then
  src="$MAIN/settings.json"; [ -s "$src" ] || src=/dev/stdin
  jq --arg cmd "bash $DIR/statusline-with-usage.sh" '
    del(.skipDangerousModePermissionPrompt, .skipAutoPermissionPrompt, .env, .apiKeyHelper, .hooks, .enabledPlugins, .extraKnownMarketplaces)
    | .permissions = {deny: (.permissions.deny // [])}
    | (if .statusLine then .statusLine.command = $cmd else . end)
    | .permissions.deny = ((.permissions.deny // []) + (["", "_Sage", "_Duet", "_Atlas"] | map("mcp__claude_ai_Agent_Hub" + ., "mcp__claude_ai_Agent_Hub" + . + "__*")) | unique)
  ' "$src" <<<'{}' >"$DIR/settings.json.new"
  mv "$DIR/settings.json.new" "$DIR/settings.json"; chmod 600 "$DIR/settings.json"; echo "wrote   settings.json"
fi
export CLAUDE_CONFIG_DIR="$DIR"
"$REPO/scripts/claude-retention.sh"
# plugins: the first account's list, each from its own marketplace. One that fails is named and does not stop the rest.
HUB_MARKET="${HUB_REPO:-$REPO}/integrations/claude-code"
claude plugin marketplace list 2>/dev/null | grep -q agent-infra || claude plugin marketplace add "$HUB_MARKET" >/dev/null
have="$(claude plugin list 2>/dev/null || true)"
for p in agent-hub@agent-infra $(jq -r '.enabledPlugins // {} | to_entries[] | select(.value) | .key' "$MAIN/settings.json" 2>/dev/null); do
  if grep -qF "$p" <<<"$have"; then echo "ok      $p"; continue; fi
  if claude plugin install "$p" >/dev/null 2>&1; then echo "added   $p"; have="$have $p"; else echo "LATER   $p: could not be installed yet (try again after signing in)"; fi
done
grep -qF "agent-hub@agent-infra" <<<"$have" || { echo "the Agent Hub plugin is missing: this account would not be on the hub" >&2; exit 1; }
if [ -x "$HOME/.local/bin/cua-driver" ] && ! claude mcp get cua-driver >/dev/null 2>&1; then
  claude mcp add --scope user cua-driver -- "$HOME/.local/bin/cua-driver" mcp >/dev/null && echo "added   cua-driver"
fi
if [ "$TERMINAL" = 1 ]; then
  rc="${ZSHRC_FILE:-$HOME/.zshrc}"
  start='# >>> agent-infra second account' end='# <<< agent-infra second account'
  block="$start (scripts/setup-account.sh): \`claude\` in Apple's Terminal only; Ghostty and tmux keep ~/.claude
if [ \"\${TERM_PROGRAM:-}\" = Apple_Terminal ] && [ -z \"\${TMUX:-}\" ]; then
  claude() { CLAUDE_CONFIG_DIR=\"\${CLAUDE_CONFIG_DIR:-$DIR}\" command claude \"\$@\"; }
fi
$end"
  touch "$rc"
  if grep -qF "$start" "$rc" && ! grep -qF "$end" "$rc"; then echo "$rc has a damaged block of this script: remove it by hand" >&2; exit 1; fi
  old="$(awk -v s="$start" -v e="$end" 'index($0,s)==1{on=1} on{print} index($0,e)==1{on=0}' "$rc")"
  if [ "$old" = "$block" ]; then echo "ok      the Terminal app already uses $DIR ($rc)"; else
    rest="$(awk -v s="$start" -v e="$end" 'index($0,s)==1{on=1} !on{print} index($0,e)==1{on=0}' "$rc")"
    printf '%s\n\n%s\n' "$rest" "$block" >"$rc.agent-infra.new"
    cat "$rc.agent-infra.new" >"$rc"; rm -f "$rc.agent-infra.new"   # written in place: a linked file stays one
    echo "set     \`claude\` in the Terminal app uses $DIR ($rc)"
  fi
fi
echo "Next: open Terminal, run \`claude\` and sign in with the other account."
