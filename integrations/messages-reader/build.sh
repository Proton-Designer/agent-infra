#!/usr/bin/env bash
# Builds and installs the Messages reader (reader.c), the one program on the Mac Mini that gets Full Disk Access
# (docs/board/MINI-SETUP.md E). Run by hand only: no deploy script calls it.
#
#   integrations/messages-reader/build.sh             builds and installs it, if none is installed
#   integrations/messages-reader/build.sh --replace   also over an installed one. A NEW BINARY LOSES THE PERMISSION: it has to
#                                                     be given again in System Settings
#
# It is signed ad hoc with a fixed identifier and the hardened runtime (so that no library can be pushed into it through the
# environment), and installed outside the repository, at a path that stays.
# Env overrides (tests): CLANG, CODESIGN, BIN_DIR.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
BIN_DIR="${BIN_DIR:-$HOME/Library/Application Support/agent-infra/bin}"
CLANG="${CLANG:-/usr/bin/clang}"; CODESIGN="${CODESIGN:-/usr/bin/codesign}"
DEST="$BIN_DIR/messages-reader"
IDENT=com.agent-infra.messages-reader

replace=0
case "${1:-}" in
  "") ;;
  --replace) replace=1 ;;
  *) echo "usage: build.sh [--replace]" >&2; exit 2 ;;
esac

if [ -e "$DEST" ] && [ "$replace" != 1 ]; then
  echo "$DEST is already there (version $("$DEST" --version 2>/dev/null || echo unknown)) and was left as it is." >&2
  echo "A new binary loses Full Disk Access. If that is what you want: build.sh --replace" >&2
  exit 1
fi

mkdir -p "$BIN_DIR"
new="$(mktemp "$BIN_DIR/.messages-reader.XXXXXX")"
trap 'rm -f "$new"' EXIT
"$CLANG" -std=c11 -Wall -Wextra -Werror -O2 -fstack-protector-strong -D_FORTIFY_SOURCE=2 -fPIE \
  -o "$new" "$HERE/reader.c" -lsqlite3
"$CODESIGN" --force --sign - --identifier "$IDENT" --options runtime "$new"
chmod 755 "$new"
# a rename, never a write into the old file: macOS kills a signed program that is changed in place
mv -f "$new" "$DEST"
echo "installed $DEST (version $("$DEST" --version))"
echo "Full Disk Access has to be given to exactly this file (docs/board/MINI-SETUP.md E)."
