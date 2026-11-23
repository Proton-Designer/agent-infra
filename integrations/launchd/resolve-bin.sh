#!/usr/bin/env bash
# Source me: `resolve_bin NAME` prints the absolute path of an executable the way the USER's login shell would find it
# (a LaunchAgent has a minimal PATH, so `claude` in ~/.local/bin is invisible to it: TASK-067). Order: the override variable
# (NAME in upper case + _BIN, e.g. CLAUDE_BIN), `$RESOLVER_SHELL "command -v NAME"` (default `zsh -lc`), then the usual
# install directories (RESOLVE_DIRS overrides that list, for tests). Prints nothing and returns 1 when it is not found. Paths with characters outside [A-Za-z0-9._/@+-]
# are refused (they go into a plist).
resolve_bin() {
  local name="$1" var cand out dir
  var="$(printf '%s' "$name" | tr '[:lower:]-' '[:upper:]_')_BIN"
  cand="${!var:-}"
  if [ -z "$cand" ]; then
    # shellcheck disable=SC2086
    out="$(${RESOLVER_SHELL:-zsh -lc} "command -v $name" 2>/dev/null </dev/null | tail -n 1 || true)"
    case "$out" in /*) cand="$out" ;; esac
  fi
  if [ -z "$cand" ] || [ ! -x "$cand" ]; then
    cand=""
    for dir in ${RESOLVE_DIRS:-$HOME/.local/bin /opt/homebrew/bin /usr/local/bin}; do
      [ -x "$dir/$name" ] && { cand="$dir/$name"; break; }
    done
  fi
  [ -n "$cand" ] && [ -x "$cand" ] || return 1
  [[ "$cand" =~ ^/[A-Za-z0-9._/@+-]+$ ]] || { echo "resolve-bin: $name resolved to a path with unexpected characters: refusing" >&2; return 1; }
  printf '%s\n' "$cand"
}
