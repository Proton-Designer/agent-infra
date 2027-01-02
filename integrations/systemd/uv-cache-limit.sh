#!/usr/bin/env bash
# uv's cache over its limit (UV_CACHE_MAX_GB, default 5) is pruned; still over it, it is emptied. Environments keep working: what they
# use is linked or copied into them. uv's own lock keeps this from a run that is installing.
set -euo pipefail
UV="${UV_BIN:-uv}"
max=$(( ${UV_CACHE_MAX_GB:-5} * 1024 * 1024 ))
dir="$("$UV" cache dir)"
[ -d "$dir" ] || { echo "no cache yet"; exit 0; }
size_kb() { du -sk "$dir" | cut -f1; }
was="$(size_kb)"
if [ "$was" -le "$max" ]; then echo "uv cache: $((was / 1024)) MB, under the limit"; exit 0; fi
"$UV" cache prune --ci
if [ "$(size_kb)" -gt "$max" ]; then "$UV" cache clean; fi
now=0; [ ! -d "$dir" ] || now="$(size_kb)"
echo "uv cache: $((was / 1024)) MB, now $((now / 1024)) MB"
