#!/usr/bin/env bash
# CHANNEL-PLUGIN: let the agent-hub plugin be a Claude Code channel without a development flag or a per-launch dialog.
# Merges managed-settings.json (next to this file) into /Library/Application Support/ClaudeCode/managed-settings.json: existing keys
# stay, `channelsEnabled` is set, and our {marketplace, plugin} entry is added to `allowedChannelPlugins` once. Needs root, so the owner
# runs it: `sudo bash <repo>/integrations/claude-code/install-managed-settings.sh`. Agents never run it. MANAGED_SETTINGS overrides the target (tests).
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
target="${MANAGED_SETTINGS:-/Library/Application Support/ClaudeCode/managed-settings.json}"
mkdir -p "$(dirname "$target")"
python3 - "$here/managed-settings.json" "$target" <<'PY'
import json, os, sys, tempfile
want = json.load(open(sys.argv[1]))
path = sys.argv[2]
have = json.load(open(path)) if os.path.exists(path) else {}
have["channelsEnabled"] = True
allow = have.setdefault("allowedChannelPlugins", [])
for entry in want["allowedChannelPlugins"]:
    if entry not in allow:
        allow.append(entry)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
with os.fdopen(fd, "w") as f:
    json.dump(have, f, indent=2); f.write("\n")
os.chmod(tmp, 0o644)
os.replace(tmp, path)
print("merged into", path)
PY
