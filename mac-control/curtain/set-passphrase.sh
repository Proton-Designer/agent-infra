#!/bin/bash
# Set the curtain's secret passphrase. Run it yourself, in a terminal on the Mini.
# Only a salted SHA-256 hash and the length are stored (~/.config/agent-infra/curtain-secret.json, 0600).
# Use printable ASCII only (letters, digits, symbols, spaces); it's typed blind, case-sensitive.
set -euo pipefail

DIR="$HOME/.config/agent-infra"
OUT="$DIR/curtain-secret.json"
mkdir -p "$DIR"; chmod 700 "$DIR"

read -r -s -p "New curtain passphrase (8+ chars): " P1; echo
read -r -s -p "Again: " P2; echo
[[ "$P1" == "$P2" ]] || { echo "Didn't match."; exit 1; }
(( ${#P1} >= 8 )) || { echo "Too short."; exit 1; }
LC_ALL=C; [[ "$P1" =~ ^[[:print:]]+$ ]] || { echo "Printable ASCII only."; exit 1; }

SALT="$(openssl rand -hex 16)"
HASH="$(printf '%s%s' "$SALT" "$P1" | shasum -a 256 | awk '{print $1}')"
umask 077
printf '{"salt":"%s","hash":"%s","len":%d}\n' "$SALT" "$HASH" "${#P1}" > "$OUT"
unset P1 P2
echo "Saved. The curtain will accept it from now on."
