#!/usr/bin/env bash
# After a change of a file here: writes its SHA-256 into install.sh (a test says when that was forgotten).
set -euo pipefail
cd "$(dirname "$0")"
for f in locked.h reader.c allow.c uninstall.sh; do
  sum="$( (sha256sum "$f" 2>/dev/null || shasum -a 256 "$f") | cut -d' ' -f1)"
  sed -E "s/^[^ ]+  ${f//./\\.}\$/$sum  $f/" install.sh >install.sh.new
  cat install.sh.new >install.sh
  rm install.sh.new
done
