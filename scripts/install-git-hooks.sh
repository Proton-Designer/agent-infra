#!/usr/bin/env bash
# Install the tracked git hooks into a repository (default: this one). RULES.md pipeline_hygiene.
#   scripts/install-git-hooks.sh [REPO]               install post-merge, post-commit and commit-msg
#   scripts/install-git-hooks.sh --uninstall [REPO]   remove the ones this script installed
# A hook that is not ours is never overwritten or removed. Safe to run again.
set -euo pipefail
src="$(cd "$(dirname "$0")" && pwd -P)/git-hooks/pipeline-refs"
remove=0
[ "${1:-}" = "--uninstall" ] && { remove=1; shift; }
repo="${1:-$(dirname "$0")/..}"
hooks="$(git -C "$repo" rev-parse --path-format=absolute --git-path hooks)"
mark="installed by scripts/install-git-hooks.sh"
mkdir -p "$hooks"
rc=0
for name in post-merge post-commit commit-msg; do
  dst="$hooks/$name"
  if [ -e "$dst" ] && ! grep -q "$mark" "$dst"; then
    echo "$name: a hook that is not ours is there already; left as it is ($dst)" >&2
    rc=1
    continue
  fi
  if [ "$remove" = 1 ]; then
    rm -f "$dst" && echo "$name: removed"
    continue
  fi
  cp "$src" "$dst.new" && chmod 755 "$dst.new" && mv -f "$dst.new" "$dst"
  echo "$name: installed"
done
exit "$rc"
