#!/usr/bin/env bash
# MUSE-HUB: create the hub agent `halford` (Meta Muse), join spectre-desk and agents-direct, write its token ONCE to
# ~/Documents/Muse-Halford-Hub-Access.md (mode 600; never printed). Run on the Mini after deploy:
#   scripts/muse-halford.sh [--webhook-url https://HOST/PATH --token-item KEYCHAIN_ITEM] [--rotate]
# The webhook host must be on HUB_WAKE_HTTP_HOSTS and the item on HUB_WAKE_SECRET_ITEMS in prod.env (the hub restarted since).
set -euo pipefail
exec "$(dirname "$0")/prod.sh" hub agent muse-setup "$@"
