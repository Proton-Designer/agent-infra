#!/usr/bin/env bash
# Publish the PUBLIC MCP endpoint over Tailscale Funnel and keep everything else tailnet-only (ADR 0010).
#   scripts/tailscale-expose.sh apply     Funnel 443 -> http://127.0.0.1:8720 (public app ONLY);
#                                         private Serve on 8443 (tailnet only): / -> :8700 (the hub, at the ROOT: the
#                                         dashboard redirects to absolute paths), /brain -> :8710
#   scripts/tailscale-expose.sh check     FAILS (exit 1, loud) if anything but 127.0.0.1:8720 is funnelled,
#                                         if 8443 is funnelled, or if the funnel has any other path/target
#                                         (--require: exit 3 when nothing is funnelled)
#   scripts/tailscale-expose.sh off       remove what apply installed (funnel 443, the 8443 paths, the Neo4j ports)
# TASK-039, TAILNET-ONLY remote access to Neo4j (never funnelled; `check` FAILS if either is): apply also publishes
#   Neo4j Browser  https://<dns>:7473 -> http://127.0.0.1:7474   and   bolt+s  <dns>:7687 (TLS terminated by
#   tailscaled) -> tcp://127.0.0.1:7687. Skip with `apply --no-neo4j`. `check --require-neo4j` exits 4 if they are absent.
#   Syntax: tailscale serve --bg --https=7473 http://127.0.0.1:7474 ; tailscale serve --bg --tls-terminated-tcp=7687
#   tcp://127.0.0.1:7687 (tailscale.com/docs/reference/tailscale-cli/serve; any port is allowed for Serve).
#   apply REFUSES to publish Neo4j unless it rejects an unauthenticated request (checked first, nothing changed if not).
# Remote login (userspace tailscaled has no TUN: plain ssh/vnc to the node reach nothing without a Serve forward):
#   apply --ssh   tcp 22   -> 127.0.0.1:22   (Remote Login must be on; sshd config is NOT touched: key-only is yours)
#   apply --vnc   tcp 5900 -> 127.0.0.1:5900 (Screen Sharing must be on)
#   Raw `serve --tcp` forwards, tailnet only, NEVER funnelled (`check` FAILS if 22/5900 are). apply is DECLARATIVE: what
#   it was not asked for (--no-neo4j, no --ssh/--vnc) is removed if an earlier apply published it.
#   check --require-ssh / --require-vnc exit 5 if absent. `ports` prints what is published (neo4j=on ssh=off vnc=on).
#   A bare apply refuses to remove the ssh forward from inside a session that came through it (--force overrides);
#   Neo4j auth OFF = refuse, Neo4j unreachable = skipped with a warning; --ssh warns if sshd allows passwords. Production: scripts/tailscale-expose.sh apply --ssh --vnc
# Idempotent. Prints the public base URL (HUB_PUBLIC_BASE_URL) from `tailscale status --json` DNSName.
# CLI syntax checked 2026-11-22 against tailscale.com/docs/reference/tailscale-cli/{funnel,serve} and
# cmd/tailscale/cli/serve_v2.go: `tailscale funnel --bg --https=443 <target>`, `tailscale serve --bg
# --https=8443 <target>` (root) / `--set-path=/brain <target>`, `... off`, `status --json`. Funnel ports: 443, 8443, 10000 only.
# TAILSCALE_BIN overrides the binary (tests use a fake); default ~/.local/bin/ts (userspace tailscaled wrapper), then `tailscale`. NOT verified against a real tailscaled yet (NU-1).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd -P)"
CHECK="$HERE/tailscale_expose_check.py"
PUBLIC_URL_TARGET="http://127.0.0.1:8720"
HUB_URL_TARGET="http://127.0.0.1:8700"
BRAIN_URL_TARGET="http://127.0.0.1:8710"
NEO4J_WEB_TARGET="http://127.0.0.1:7474"
NEO4J_BOLT_TARGET="tcp://127.0.0.1:7687"
cmd="${1:-}"; [ $# -gt 0 ] && shift || true

die() { echo "tailscale-expose: $*" >&2; exit 1; }

# Which CLI: TAILSCALE_BIN, else ~/.local/bin/ts (the wrapper installed by
# integrations/launchd/install-tailscaled.sh: the Mini runs a USERSPACE tailscaled on a custom socket, which
# the plain `tailscale` command cannot reach), else `tailscale` on PATH, else the macOS app's CLI.
# Nothing here needs a TUN interface: only `status --json`, `serve status --json` and funnel/serve to
# http://127.0.0.1:<port> (tailscaled proxies those itself, in userspace mode too).
find_ts() {
  if [ -n "${TAILSCALE_BIN:-}" ]; then echo "$TAILSCALE_BIN"; return 0; fi
  if [ -x "$HOME/.local/bin/ts" ]; then echo "$HOME/.local/bin/ts"; return 0; fi
  command -v tailscale 2>/dev/null && return 0
  [ -x /Applications/Tailscale.app/Contents/MacOS/Tailscale ] && { echo /Applications/Tailscale.app/Contents/MacOS/Tailscale; return 0; }
  return 1
}

TMP="$(mktemp -d "${TMPDIR:-/tmp}/ts-expose.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

snapshot() {  # writes $TMP/serve.json and $TMP/status.json; fails loudly if the CLI does
  "$TS" status --json >"$TMP/status.json" </dev/null || die "'tailscale status --json' failed (is tailscaled running and logged in?)"
  "$TS" serve status --json >"$TMP/serve.json" </dev/null || die "'tailscale serve status --json' failed"
  [ -s "$TMP/serve.json" ] || echo '{}' >"$TMP/serve.json"
}

run_check() { python3 "$CHECK" check "$TMP/serve.json" "$TMP/status.json" "$@"; }

if ! TS="$(find_ts)"; then
  if [ "$cmd" = "check" ]; then
    echo "tailscale: not installed (the public endpoint cannot be published; nothing is exposed)"
    [[ " $* " == *" --require "* ]] && exit 3
    exit 0
  fi
  die "tailscale is not installed (Ayman installs it: NU-1). Set TAILSCALE_BIN if it is elsewhere."
fi

remove_neo4j() { "$TS" serve --https=7473 off </dev/null || echo "   (7473: not removed, see above)"; "$TS" serve --tls-terminated-tcp=7687 off </dev/null || echo "   (7687: not removed, see above)"; }
remove_tcp() { "$TS" serve --tcp="$1" off </dev/null || echo "   (tcp $1: not removed, see above)"; }

case "$cmd" in
  check)
    snapshot
    rc=0; run_check "$@" || rc=$?
    # a violation (1) always wins; only a clean check goes on to confirm Neo4j rejects unauthenticated requests
    if [ "$rc" = 0 ] && [[ " $* " == *" --require-neo4j "* ]] && ! python3 "$CHECK" neo4j-auth; then
      echo "tailscale-expose: --require-neo4j: Neo4j is published but its authentication cannot be confirmed ON" >&2; rc=4
    fi
    exit "$rc"
    ;;
  ports)   # `neo4j=on|off ssh=on|off vnc=on|off`: what is published right now (the drills compare before/after)
    snapshot
    python3 "$CHECK" ports "$TMP/serve.json"
    ;;
  apply)
    NEO4J=1; SSH=0; VNC=0; FORCE=0
    for a in "$@"; do
      case "$a" in
        --no-neo4j) NEO4J=0 ;;
        --force) FORCE=1 ;;
        --ssh) SSH=1 ;;
        --vnc) VNC=1 ;;
        *) die "apply: unknown option $a (--no-neo4j, --ssh, --vnc, --force)" ;;
      esac
    done
    NEO4J_SKIPPED=0
    if [ "$NEO4J" = 1 ]; then
      prc=0; python3 "$CHECK" neo4j-auth || prc=$?
      if [ "$prc" = 1 ]; then
        die "refusing to publish Neo4j on the tailnet: it accepts unauthenticated requests (authentication is OFF). Nothing was changed. Fix Neo4j, or use --no-neo4j."
      elif [ "$prc" != 0 ]; then   # cannot tell (Neo4j down?): never publish it unverified, but do not block the rest
        echo "tailscale-expose: WARNING: Neo4j's authentication could not be checked (Neo4j down?): its ports are NOT published this time; the rest is applied. Rerun when Neo4j is up." >&2
        NEO4J=0; NEO4J_SKIPPED=1
      fi
    fi
    snapshot
    python3 "$CHECK" dns "$TMP/status.json" >"$TMP/dns" || exit 1
    DNS="$(cat "$TMP/dns")"
    grep -q '"BackendState"[[:space:]]*:[[:space:]]*"Running"' "$TMP/status.json" || die "tailscale is not Running (log in first)"
    # Check BEFORE changing anything (review S1): a foreign funnel, an extra path or a wrong target that is
    # already live would stay public while apply adds its own handler. Refuse, change nothing.
    if ! run_check >"$TMP/pre.out" 2>"$TMP/pre.err"; then
      cat "$TMP/pre.out" "$TMP/pre.err" >&2
      die "refusing to apply: the CURRENT exposure already violates ADR 0010 (see FAIL lines). Nothing was changed. Run '$0 off', remove what is left yourself (tailscale funnel --https=<port> off, or 'tailscale serve reset' which clears ALL serve/funnel config), then apply again."
    fi
    PORTS="$(python3 "$CHECK" ports "$TMP/serve.json")" || die "cannot read the current serve config (ports): nothing was changed"
    # a bare `apply` is declarative and would CLOSE the ssh forward: never cut the very session that runs it
    if [ "$SSH" = 0 ] && [[ "$PORTS" == *ssh=on* ]] && [ "$FORCE" = 0 ]; then
      from="${SSH_CONNECTION:-}"   # not set outside an ssh session: bash 5 stops at the unset name here, the Mini's 3.2 did not
      case "${from%% *}" in
        127.0.0.1|::1) die "refusing to remove the ssh forward: this session came IN through it (SSH_CONNECTION=loopback). Use 'apply --ssh --vnc' (production), or --force if you really mean to cut it. Nothing was changed." ;;
      esac
    fi
    echo ">> Funnel 443 -> $PUBLIC_URL_TARGET (public app only)"
    "$TS" funnel --bg --https=443 "$PUBLIC_URL_TARGET" </dev/null
    echo ">> Serve (tailnet only) 8443: / -> $HUB_URL_TARGET, /brain -> $BRAIN_URL_TARGET"
    "$TS" serve --https=8443 --set-path=/hub off </dev/null >/dev/null 2>&1 || true   # the old /hub mount, if any
    "$TS" serve --bg --yes --https=8443 "$HUB_URL_TARGET" </dev/null
    "$TS" serve --bg --yes --https=8443 --set-path=/brain "$BRAIN_URL_TARGET" </dev/null
    REQ=(--require)
    if [ "$NEO4J" = 0 ] && [ "$NEO4J_SKIPPED" = 0 ] && [[ "$PORTS" == *neo4j=on* ]]; then
      echo ">> removing the Neo4j ports (--no-neo4j)"; remove_neo4j
    fi
    if [ "$SSH" = 0 ] && [[ "$PORTS" == *ssh=on* ]]; then echo ">> removing the ssh forward (no --ssh)"; remove_tcp 22; fi
    if [ "$VNC" = 0 ] && [[ "$PORTS" == *vnc=on* ]]; then echo ">> removing the screen sharing forward (no --vnc)"; remove_tcp 5900; fi
    if [ "$SSH" = 1 ] || [ "$VNC" = 1 ]; then
      what=""; [ "$SSH" = 1 ] && what="ssh :22 "; [ "$VNC" = 1 ] && what="${what}screen sharing :5900 "
      echo "tailscale-expose: NOTE: ${what}now reachable from EVERY tailnet node: limit the ports to the MacBook with a tailnet ACL/grant (Ayman, NU-17)." >&2
    fi
    if [ "$SSH" = 1 ]; then
      src=0; python3 "$CHECK" sshd-auth >&2 || src=$?
      [ "$src" = 0 ] || echo "tailscale-expose: WARNING: sshd is not key-only (or could not be read): set PasswordAuthentication no and KbdInteractiveAuthentication no yourself (this script never edits sshd config; NU-17)." >&2
      echo ">> Serve (tailnet only) tcp 22 -> 127.0.0.1:22 (Remote Login; sshd config untouched)"
      "$TS" serve --bg --yes --tcp=22 tcp://127.0.0.1:22 </dev/null
      REQ+=(--require-ssh)
    fi
    if [ "$VNC" = 1 ]; then
      echo ">> Serve (tailnet only) tcp 5900 -> 127.0.0.1:5900 (Screen Sharing)"
      "$TS" serve --bg --yes --tcp=5900 tcp://127.0.0.1:5900 </dev/null
      REQ+=(--require-vnc)
    fi
    if [ "$NEO4J" = 1 ]; then
      echo ">> Serve (tailnet only) 7473: Neo4j Browser -> $NEO4J_WEB_TARGET ; 7687: bolt+s (TLS terminated) -> $NEO4J_BOLT_TARGET"
      "$TS" serve --bg --yes --https=7473 "$NEO4J_WEB_TARGET" </dev/null
      "$TS" serve --bg --yes --tls-terminated-tcp=7687 "$NEO4J_BOLT_TARGET" </dev/null
      REQ+=(--require-neo4j)
    fi
    snapshot
    run_check "${REQ[@]}" || { echo "tailscale-expose: apply finished but the check FAILED: see above" >&2; exit 1; }
    echo
    echo "public base URL (set HUB_PUBLIC_BASE_URL to this):  https://$DNS"
    echo "private, tailnet only:  https://$DNS:8443/ (hub, dashboard at /dashboard)   https://$DNS:8443/brain"
    [ "$SSH" = 1 ] && echo "private, tailnet only:  ssh aymanmohammed@$DNS   (tcp 22 forward)"
    [ "$VNC" = 1 ] && echo "private, tailnet only:  vnc://$DNS   (tcp 5900 forward)"
    if [ "$NEO4J" = 1 ]; then echo "private, tailnet only:  Neo4j Browser https://$DNS:7473  (connect URL: bolt+s://$DNS:7687; see docs/runbooks/remote-access.md)"; fi
    ;;
  off)
    snapshot
    echo ">> removing the Funnel on 443, the Serve paths on 8443 and the private forwards (Neo4j, ssh, screen sharing)"
    "$TS" funnel --https=443 off </dev/null || echo "   (no funnel on 443)"
    "$TS" serve --https=8443 off </dev/null || echo "   (no hub root on 8443)"
    "$TS" serve --https=8443 --set-path=/hub off </dev/null >/dev/null 2>&1 || true   # the old /hub mount, if any
    "$TS" serve --https=8443 --set-path=/brain off </dev/null || echo "   (no /brain on 8443)"
    PORTS="$(python3 "$CHECK" ports "$TMP/serve.json")" || die "cannot read the serve config (ports): not removing private forwards blindly; run 'tailscale serve status --json'"
    [[ "$PORTS" == *neo4j=on* ]] && remove_neo4j
    [[ "$PORTS" == *ssh=on* ]] && remove_tcp 22
    [[ "$PORTS" == *vnc=on* ]] && remove_tcp 5900
    snapshot
    PORTS="$(python3 "$CHECK" ports "$TMP/serve.json")" || die "cannot read the serve config after removal (ports)"
    if [[ "$PORTS" == *=on* ]]; then
      echo "tailscale-expose: a private forward is STILL published ($PORTS): remove it with '$TS serve --tcp=<port> off' / '--https=7473 off'" >&2; exit 1
    fi
    run_check || { echo "tailscale-expose: something else is still funnelled (not ours): remove it with 'tailscale funnel --https=<port> off'" >&2; exit 1; }
    ;;
  *)
    sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//' >&2
    exit 64
    ;;
esac
