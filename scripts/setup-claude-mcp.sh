#!/usr/bin/env bash
# Registers the MCP servers this project's agents use, for the CURRENT Claude account/config dir
# (ADR 0009: anything configured per account must be reproducible by a script). Idempotent.
# Scope "local" = this project only, stored in the account's config (~/.claude.json), never in the repo.
# Each server signs in via OAuth on first use (/mcp in a Claude Code session); no secrets here.
set -euo pipefail
cd "$(dirname "$0")/.."
scripts/claude-retention.sh
python3 scripts/permission_allowlist.py --install
add() { # name url
  if claude mcp get "$1" >/dev/null 2>&1; then echo "ok      $1 (already registered)"; else
    claude mcp add --transport http --scope local "$1" "$2" && echo "added   $1 -> $2"; fi
}
# Cloudflare API (Code Mode: whole Cloudflare API + docs). Checked 2026-11-21:
# developers.cloudflare.com/agents/model-context-protocol/cloudflare/servers-for-cloudflare
add cloudflare-api https://mcp.cloudflare.com/mcp

# Agent Hub plugin for Claude Code (identity, presence, doorbell, hub tools). Needs HUB_REPO (and HUB_MACHINE when
# `hostname -s` is not the machine name) in the shell env, e.g. ~/.zshenv. Launcher token: Keychain item agent-hub-launcher.
claude plugin marketplace list 2>/dev/null | grep -q agent-infra || claude plugin marketplace add ./integrations/claude-code
claude plugin list 2>/dev/null | grep -q 'agent-hub@agent-infra' || claude plugin install agent-hub@agent-infra
