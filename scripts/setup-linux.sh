#!/usr/bin/env bash
# Make a Linux computer (Ubuntu 24.04, also inside WSL2 with systemd on) a host for agent teams, from nothing. May run again.
#   scripts/setup-linux.sh <machine> <hub-url> [--dry-run]         e.g.  workbench https://hub.example.ts.net:8443
# Run it as the user the agents run as. On a computer that has no copy of the repository yet, this one file is enough: it clones it
# (AGENT_INFRA_DIR, default ~/agent-infra) and goes on from there. A copy that is already there is used as it is, never updated.
# It asks for the sudo password when packages are missing. It holds no secret and asks for none: what only you can do (Claude Code and
# its sign-in, the two hub tokens) is listed at the end under NEEDS YOU; do it and run this again.
# UV_CACHE_MAX_GB=<number>|off: the daily limit of uv's cache (see install-units.sh). Env overrides (tests): AGENT_INFRA_URL,
# AGENT_INFRA_DIR, OS_RELEASE, SYSTEMD_DIR.
set -euo pipefail
PACKAGES=(git tmux zsh jq procps lsof build-essential curl ca-certificates python3)
UV_VERSION=0.14.0   # the release file is checked against these sums
UV_SHA_x86_64=5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9
UV_SHA_aarch64=8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef
URL="${AGENT_INFRA_URL:-https://github.com/Proton-Designer/agent-infra}"

DRY=0; args=()
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    -*) echo "unknown option: $a" >&2; exit 2 ;;
    *) args+=("$a") ;;
  esac
done
[ "${#args[@]}" -eq 2 ] || { echo "usage: $0 <machine> <hub-url> [--dry-run]" >&2; exit 2; }
MACHINE="${args[0]}" HUB_URL="${args[1]}"
[[ "$MACHINE" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || { echo "machine must be like 'workbench'" >&2; exit 2; }
[[ "$HUB_URL" =~ ^https?://[A-Za-z0-9._:/-]+$ ]] || { echo "hub-url has characters that are not allowed" >&2; exit 2; }

say() { echo "==> $*"; }
die() { echo "FAIL: $*" >&2; exit 1; }
TODO=()
needs() { TODO+=("$1"); echo "NEEDS YOU: $1"; }
act() { # "description" command...
  local d="$1"; shift
  if [ "$DRY" = 1 ]; then echo "[dry-run] $d"; else echo "$d"; "$@"; fi
}

say "1/7 This computer"
[ "$(uname -s)" = Linux ] || die "this is for Linux; on a Mac use scripts/setup-macbook.sh"
[ "$(id -u)" != 0 ] || die "run this as the user the agents run as, not as root"
# shellcheck disable=SC1090
( . "${OS_RELEASE:-/etc/os-release}"; case " ${ID:-} ${ID_LIKE:-} " in *" ubuntu "*|*" debian "*) ;; *) exit 1 ;; esac ) \
  || die "only Ubuntu and Debian are known here (apt)"
if [ ! -d "${SYSTEMD_DIR:-/run/systemd/system}" ]; then
  die "systemd is not running. In WSL2: put the two lines  [boot]  and  systemd=true  into /etc/wsl.conf, run  wsl --shutdown  in Windows, open it again"
fi
case "$(uname -m)" in
  x86_64) ARCH=x86_64 UV_SHA="$UV_SHA_x86_64" ;;
  aarch64|arm64) ARCH=aarch64 UV_SHA="$UV_SHA_aarch64" ;;
  *) die "no uv build is pinned for $(uname -m)" ;;
esac
echo "ok      Linux $ARCH, systemd runs"

say "2/7 Packages"
missing=()
for p in "${PACKAGES[@]}"; do
  [ "$(dpkg-query -W -f '${db:Status-Status}' "$p" 2>/dev/null || true)" = installed ] || missing+=("$p")
done
if [ "${#missing[@]}" -eq 0 ]; then echo "ok      all there"
else
  act "apt: update" sudo apt-get update -qq
  act "apt: install ${missing[*]}" sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "${missing[@]}"
fi

say "3/7 uv"
export PATH="$HOME/.local/bin:$PATH"
install_uv() {
  local tmp name="uv-$ARCH-unknown-linux-gnu"
  tmp="$(mktemp -d)"
  curl -fsSL --retry 3 -o "$tmp/uv.tar.gz" "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$name.tar.gz"
  echo "$UV_SHA  $tmp/uv.tar.gz" | sha256sum -c --quiet - || { rm -rf "$tmp"; die "uv $UV_VERSION is not the file that was pinned"; }
  tar -xzf "$tmp/uv.tar.gz" -C "$tmp" --no-same-owner
  mkdir -p "$HOME/.local/bin"
  install -m 755 "$tmp/$name/uv" "$tmp/$name/uvx" "$HOME/.local/bin/"
  rm -rf "$tmp"
  # uv's cache is only ours to keep small where nobody had uv before (integrations/systemd/install-units.sh)
  mkdir -p "$HOME/.local/state/agent-hub"; : >"$HOME/.local/state/agent-hub/uv-from-setup"
}
if command -v uv >/dev/null 2>&1; then echo "ok      $(uv --version) at $(command -v uv)"
else act "install uv $UV_VERSION into ~/.local/bin" install_uv; fi

say "4/7 Repository"
self="${BASH_SOURCE[0]:-}"; REPO=""
if [ -f "$self" ]; then REPO="$(cd "$(dirname "$self")/.." && pwd)"; fi
if [ -z "$REPO" ] || [ ! -f "$REPO/integrations/systemd/install-units.sh" ]; then REPO="${AGENT_INFRA_DIR:-$HOME/agent-infra}"; fi
if [ -f "$REPO/integrations/systemd/install-units.sh" ]; then echo "ok      $REPO"
elif [ -e "$REPO" ]; then die "$REPO is there but is not this repository (or an old copy of it)"
else act "clone $URL into $REPO" git clone -q "$URL" "$REPO"; fi

say "5/7 Python and packages of the hub"
changes() { # from what `uv sync --dry-run` says: "old -> new" per package that is there at another version than the lock's
  awk '$1 == "-" || $1 == "+" || $1 == "~" { split($2, p, "=="); v = p[2] == "" ? "another build" : p[2] }
    $1 == "-" { old[p[1]] = v } $1 == "+" { new[p[1]] = v } $1 == "~" { old[p[1]] = v; new[p[1]] = v " (installed again)" }
    END { for (n in old) print "        " n " " old[n] " -> " (n in new ? new[n] : "removed") }' | sort
}
build_env() {
  cd "$REPO"
  if [ -x .venv/bin/python ] && .venv/bin/python -c "" 2>/dev/null; then
    # an environment that works: it keeps its Python and what the lock does not name (--no-dev alone would take the dev tools away);
    # a package that the lock names gets the lock's version, and that is said before it happens
    local plan other sync=(uv sync --frozen --no-dev --inexact --python .venv/bin/python)
    if "${sync[@]}" -q --check >/dev/null 2>&1; then echo "ok      the .venv here has what the hub needs: left as it is"
    else
      plan="$("${sync[@]}" --dry-run 2>&1)" || { echo "$plan" >&2; die "the .venv in $REPO cannot run the hub (see above) and is left as it is. Move it away, or set AGENT_INFRA_DIR to another folder"; }
      other="$(changes <<<"$plan")"
      [ -z "$other" ] || printf 'These packages in the .venv here change to the version in uv.lock:\n%s\n' "$other"
      "${sync[@]}" -q || die "the packages could not be set in the .venv in $REPO (see above)"
      if [ -n "$other" ]; then echo "set     the hub's packages as in uv.lock, $(wc -l <<<"$other") of them from another version (listed above); all others stay"
      else echo "set     packages the hub was missing; the others stay as they were"; fi
    fi
  else # uv's own Python: the one of Ubuntu 24.04 brings SQLite 3.45
    if [ -e .venv ] || [ -L .venv ]; then # one that does not run is never built over: somebody may want what is in it
      local aside; aside=".venv.old-$(date +%Y%m%d-%H%M%S)"
      [ ! -e "$aside" ] || die "$REPO/$aside is already there: run this once more"  # never moved INTO a folder
      mv .venv "$aside"
      echo "set     the Python of the .venv here does not run: moved to $REPO/$aside, a new one is made"
    fi
    uv python install -q --managed-python 3.12
    uv sync -q --frozen --no-dev --managed-python
  fi
  .venv/bin/python -c 'import sqlite3, sys; print("ok      Python", sys.version.split()[0], "with SQLite", sqlite3.sqlite_version)'
}
act "python 3.12 and the hub's packages at the versions of uv.lock, in $REPO/.venv" build_env

say "6/7 Claude Code"
if command -v claude >/dev/null 2>&1; then
  echo "ok      claude at $(command -v claude)"
  echo "        the teams work only when Claude Code is signed in as this user: run  claude  once to see"
else needs "install Claude Code (https://code.claude.com/docs/en/setup) and sign in once by running  claude"; fi

say "7/7 Services"
linger() {
  [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null || true)" = yes ] && { echo "ok      they start without a login"; return 0; }
  loginctl enable-linger "$(id -un)" 2>/dev/null || sudo loginctl enable-linger "$(id -un)"
  echo "set     they start without a login"
}
if command -v claude >/dev/null 2>&1; then
  act "let this user's services run without a login" linger
  if [ "$DRY" = 1 ]; then echo "[dry-run] integrations/systemd/install-units.sh $MACHINE $HUB_URL"
  else
    out="$(bash "$REPO/integrations/systemd/install-units.sh" "$MACHINE" "$HUB_URL" 2>&1)" || { echo "$out"; die "the units could not be installed"; }
    echo "$out"
    if grep -q '^NEEDS YOU' <<<"$out"; then TODO+=("the hub tokens: the lines under 7/7"); fi
  fi
else echo "skipped: they need Claude Code"; fi
if grep -qi microsoft "/proc/sys/kernel/osrelease" 2>/dev/null; then
  echo "WSL: Windows stops this Linux when nothing of Windows uses it, services or not. See docs/runbooks/linux-host.md, \"WSL2\"."
fi

echo
if [ "${#TODO[@]}" -eq 0 ]; then echo "Done."
else
  echo "Done so far. NEEDS YOU, then run this again:"
  for t in "${TODO[@]}"; do echo "  - $t"; done
fi
