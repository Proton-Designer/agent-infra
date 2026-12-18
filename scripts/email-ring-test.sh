#!/usr/bin/env bash
# EMAIL-RING manual smoke test: send ONE ring mail through the configured hub sender (HUB_EMAIL_RING_FROM, Keychain item
# agent-hub-email-ring) to an address on HUB_EMAIL_RING_TO. Prints `sent` or `failed: <class>`; never the password.
#   scripts/email-ring-test.sh --to-check            # to the first allowlisted address
#   scripts/email-ring-test.sh --to halford@muse.ai  # to a specific allowlisted address
set -euo pipefail
args=()
for a in "$@"; do [ "$a" = "--to-check" ] || args+=("$a"); done
exec "$(dirname "$0")/prod.sh" hub agent email-ring-test "${args[@]+"${args[@]}"}"
