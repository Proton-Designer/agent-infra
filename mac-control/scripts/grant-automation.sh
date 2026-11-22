#!/bin/bash
# Trigger the macOS Automation (Apple Events) prompts so Claude Code, running in the
# terminal app that launched this script, can script these apps with osascript.
# Each command is read-only. macOS asks once per app; click OK. Apps that aren't running
# get launched. Re-running is harmless; already-answered apps don't prompt again.
# Review or revoke: System Settings → Privacy & Security → Automation.
set -u

APPS=(
  "Finder" "System Events" "Mail" "Notes" "Calendar" "Reminders" "Contacts"
  "Messages" "Safari" "Microsoft Edge" "Terminal" "Music" "Photos" "Shortcuts Events"
)

for app in "${APPS[@]}"; do
  if [[ "$app" != "System Events" && "$app" != "Shortcuts Events" ]] \
     && ! mdfind "kMDItemKind == 'Application' && kMDItemDisplayName == '$app'" | grep -q .; then
    printf '%-16s skipped (not installed)\n' "$app"; continue
  fi
  out=$(osascript -e "with timeout of 300 seconds" -e "tell application \"$app\" to get name" -e "end timeout" 2>&1)
  if [[ $? -eq 0 ]]; then
    printf '%-16s allowed\n' "$app"
  else
    printf '%-16s NOT allowed (%s)\n' "$app" "$out"
  fi
done
