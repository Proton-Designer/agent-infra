#!/bin/bash -p
# Removes the Messages reader and everything install.sh made (docs/board/MINI-SETUP.md E). The installed copy is run, which is
# root's, never the one of the repository:
#     sudo -k /Library/agent-infra-messages/uninstall
set -euo pipefail
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH
ROOT_ID=0
PLACE=/Library/agent-infra-messages
LABEL=com.agent-infra.messages-reader
PLIST=/Library/LaunchDaemons/$LABEL.plist
CHATS_LABEL=com.agent-infra.messages-chats
CHATS_PLIST=/Library/LaunchDaemons/$CHATS_LABEL.plist
GONE_S=25

main() {
  local end f
  [ $# = 0 ] || { echo "usage: sudo -k $PLACE/uninstall" >&2; exit 2; }
  [ "$(id -u)" = "$ROOT_ID" ] || { echo "run it with sudo: sudo -k $PLACE/uninstall" >&2; exit 2; }
  for f in "$CHATS_LABEL" "$LABEL"; do
    launchctl bootout "system/$f" >/dev/null 2>&1 || true
    # what counts is that it is gone: one that was not loaded makes bootout fail too. A stop takes a moment.
    end=$((SECONDS + GONE_S))
    while launchctl print "system/$f" >/dev/null 2>&1; do
      if [ "$SECONDS" -ge "$end" ]; then
        echo "$f is still loaded, nothing was removed. Run this again in a minute." >&2
        exit 1
      fi
      sleep 1
    done
  done
  rm -f "$PLIST" "$CHATS_PLIST"
  # a link in its place is not followed, and nothing but our own files is taken away
  if [ -d "$PLACE" ] && [ ! -L "$PLACE" ]; then
    for f in allowed allowed.new password password.new tries tries.new reader.sock chats.sock reader.log chats.log messages-reader \
      allow-chats chats-helper; do rm -f "$PLACE/$f"; done
    rm -f "$PLACE"/.new.*
    rm -f "$PLACE/uninstall"
    rmdir "$PLACE" || { echo "$PLACE holds something else and was left." >&2; exit 1; }
  fi
  echo "Removed. Last step, by hand: System Settings > Privacy & Security > Full Disk Access, choose messages-reader, press -."
  exit 0
}
main "$@"
