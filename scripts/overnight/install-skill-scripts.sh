#!/usr/bin/env bash
# Install the pane scripts agents actually run (the overnight-session skill's copies) from this folder. SHIP STEP for any change
# to them: run it after the deploy, since they find hub_teams/typeonce.py in the deployed checkout.
# Usage: install-skill-scripts.sh [skill-scripts-dir]      Each replaced file is kept beside it as <name>.bak.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
dest="${1:-$HOME/.claude/skills/overnight-session/scripts}"
once="${TYPEONCE:-$HOME/Library/Application Support/agent-infra/deploy/hub_teams/typeonce.py}"
[ -d "$dest" ] || { echo "no such folder: $dest" >&2; exit 2; }
[ -f "$once" ] || { echo "not installed: $once is missing (deploy first, or set TYPEONCE)" >&2; exit 3; }
for name in send-to-agent.sh self-slash.sh compact-agent.sh start-team.sh watchdog.sh; do
  if cmp -s "$here/$name" "$dest/$name"; then echo "current  $name"; continue; fi
  [ -f "$dest/$name" ] && cp -p "$dest/$name" "$dest/$name.bak"
  cp "$here/$name" "$dest/$name.new"; chmod 755 "$dest/$name.new"; mv "$dest/$name.new" "$dest/$name"   # never half a script
  echo "updated  $name"
done
