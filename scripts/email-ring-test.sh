#!/usr/bin/env bash
# EMAIL-RING manual smoke test: send ONE real ring mail through the configured hub sender (HUB_EMAIL_RING_FROM, Keychain item
# agent-hub-email-ring). It is a real doorbell: the agent behind the address (Gemini for Alfred, Muse for Halford) may start a run.
# Say where it goes; the address is printed before sending. Prints `sent` or `failed: <class>`; never the password.
#   scripts/email-ring-test.sh --to ADDRESS   # a specific address on HUB_EMAIL_RING_TO (preferred)
#   scripts/email-ring-test.sh --to-check     # the FIRST address of HUB_EMAIL_RING_TO, sorted
set -euo pipefail
args=()
for a in "$@"; do if [ "$a" = "--to-check" ]; then args+=("--first"); else args+=("$a"); fi; done
exec "$(dirname "$0")/prod.sh" hub agent email-ring-test "${args[@]+"${args[@]}"}"
