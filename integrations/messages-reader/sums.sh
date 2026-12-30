#!/usr/bin/env bash
# After a change of a file here: writes its SHA-256 into install.sh (a test says when that was forgotten).
set -euo pipefail
cd "$(dirname "$0")"
for f in locked.h list.h reader.c allow.c chats.c uninstall.sh; do
  sum="$( (sha256sum "$f" 2>/dev/null || shasum -a 256 "$f") | cut -d' ' -f1)"
  sed -E "s/^[^ ]+  ${f//./\\.}\$/$sum  $f/" install.sh >install.sh.new
  cat install.sh.new >install.sh
  rm install.sh.new
done
# the hub's page shows the install command, so it holds the SHA-256 of install.sh itself (not there in a test's copy)
page=../../hub/sources/chats_helper.py
if [ -f "$page" ]; then
  sum="$( (sha256sum install.sh 2>/dev/null || shasum -a 256 install.sh) | cut -d' ' -f1)"
  sed -E "s/^INSTALL_SHA256 = .*/INSTALL_SHA256 = \"$sum\"/" "$page" >"$page.new"
  cat "$page.new" >"$page"
  rm "$page.new"
fi
