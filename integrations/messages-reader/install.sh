#!/bin/bash -p
# Installs the Messages reader, the one program on the Mac Mini that gets Full Disk Access, and allow-chats, the one way to
# change which chats it reads (docs/board/MINI-SETUP.md E). By hand only: no deploy script calls it.
#
#   integrations/messages-reader/install.sh        changes nothing: prints the command to run, with this file's SHA-256
#
# HOW IT IS RUN. This folder belongs to the user, so any program of the user could change a file here just before sudo. The
# printed command therefore copies this one file to a folder of root's and goes on only when the copy has the SHA-256 that was
# reviewed. The copy holds the SHA-256 of every other file, takes copies of them too, and builds from those alone.
#
# What it makes, all root's and writable by nobody else: /Library/agent-infra-messages (the two programs, uninstall, the list of
# allowed chats) and /Library/LaunchDaemons/com.agent-infra.messages-reader.plist. The reader runs as the user, never as root.
# With --replace it also goes over an installed reader. A NEW READER LOSES FULL DISK ACCESS: it has to be given again. The list
# of allowed chats stays.
set -euo pipefail
# sudo on a Mac hands on PATH and HOME of the user, and a compiler looks at more: nothing of it is used
for v in $(compgen -e); do case "$v" in SUDO_UID) ;; *) unset "$v" 2>/dev/null || true ;; esac; done
PATH=/usr/bin:/bin:/usr/sbin:/sbin
HOME=/var/root
export PATH HOME
ROOT_ID=0
TOP=""
TMP_AT=/var/root
CLANG=/usr/bin/clang
CODESIGN=/usr/bin/codesign
PLACE=$TOP/Library/agent-infra-messages
LABEL=com.agent-infra.messages-reader
PLIST=$TOP/Library/LaunchDaemons/$LABEL.plist
GONE_S=25
SUMS="
f5089e2b5d5938b7fbfe1d8a99858c50f7836032a10b34b18dcd3bbd06878b59  locked.h
d59f6aa1530a425c488421d58125583aecca56e9a37f6b91a1b134ac0b82aaa2  reader.c
60b1c3a49bb8ddc24c499d6d5bf02fe64e0bae2823a58650a2a02defb9206750  allow.c
b9423738d570d8aafe4bc86ac074ea9d3bf4188d137a2b5e963e51ccdb233fee  uninstall.sh
"

fail() { echo "install: $*" >&2; exit 1; }
sum_of() { shasum -a 256 <"$1" | cut -d' ' -f1; }
# "<owner id> <mode in octal>" of a path, not of what a link points to
owner_mode() { case "$OSTYPE" in darwin*) stat -f '%u %Lp' "$1" ;; *) stat -c '%u %a' "$1" ;; esac; }

# a real folder that is root's and that nobody else can write
roots_alone() {
  local own mode
  [ -d "$1" ] && [ ! -L "$1" ] || fail "$1 is not a folder"
  read -r own mode <<<"$(owner_mode "$1")"
  [ "$own" = "$ROOT_ID" ] && [ $((8#$mode & 8#22)) = 0 ] ||
    fail "$1 is not root's alone (owner $own, mode $mode): nothing was installed"
}

print_command() {
  local here
  here="$(cd "$(dirname "$0")" && pwd)"
  cat <<TXT
Nothing was changed. The reviewed SHA-256 of install.sh must be this one:
  $(sum_of "$here/install.sh")

Then, in Terminal on the Mac Mini:

sudo -k /bin/bash -pc 'set -e; umask 077; PATH=/usr/bin:/bin:/usr/sbin:/sbin; d=\$(mktemp -d $TMP_AT/messages.XXXXXX); cp "\$1/install.sh" "\$d/"; [ "\$(shasum -a 256 <"\$d/install.sh")" = "\$2  -" ] || { echo "not the reviewed file"; exit 1; }; exec /bin/bash -p "\$d/install.sh" "\$1" "\$3"' - '$here' $(sum_of "$here/install.sh") ""
TXT
}

plist() {
  cat <<XML
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<!-- The Messages reader. launchd starts the program itself, never through a shell, so that the permission is this program's
     alone, and as the user. It opens the socket as root in root's folder: no other program can answer there. -->
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$PLACE/messages-reader</string></array>
  <key>UserName</key><string>$1</string>
  <key>Sockets</key>
  <dict>
    <key>Reader</key>
    <dict>
      <key>SockPathName</key><string>$PLACE/reader.sock</string>
      <key>SockPathOwner</key><integer>$2</integer>
      <key>SockPathMode</key><integer>384</integer>
    </dict>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>ProcessType</key><string>Background</string>
  <key>Umask</key><integer>63</integer>
  <key>StandardOutPath</key><string>$PLACE/reader.log</string>
  <key>StandardErrorPath</key><string>$PLACE/reader.log</string>
</dict>
</plist>
XML
}

# puts a file into its place with a rename: macOS kills a signed program that is changed in place
put() {
  local new
  new="$(mktemp "$(dirname "$2")/.new.XXXXXX")"
  cat "$1" >"$new"
  chmod "$3" "$new"
  mv -f "$new" "$2"
}

main() {
  local from="${1:-}" replace="${2:-}" name sum user uid end
  if [ $# = 0 ]; then
    print_command
    exit 0
  fi
  case "$replace" in "" | --replace) ;; *) fail "the last word can only be --replace" ;; esac
  [ "$(id -u)" = "$ROOT_ID" ] || fail "run the command that install.sh prints when it is started without anything"
  uid="${SUDO_UID:-0}"
  case "$uid" in "" | 0 | *[!0-9]*) fail "start it with sudo from the account whose Messages are read" ;; esac
  user="$(id -un "$uid")"
  case "$user" in "" | -* | *[!A-Za-z0-9._-]*) fail "this account name cannot stand in the plist" ;; esac

  # not local: the trap below needs it after this function has ended
  work="$(cd "$(dirname "$0")" && pwd -P)"
  roots_alone "$work" # started from the repository instead of root's copy: stop
  trap 'rm -rf "$work"' EXIT
  cd "$work"
  while read -r sum name; do
    [ -n "$name" ] || continue
    cp "$from/$name" "$work/$name"
    [ "$(sum_of "$work/$name")" = "$sum" ] || fail "$name is not the reviewed file: nothing was installed"
  done <<<"$SUMS"

  roots_alone "$TOP/"
  roots_alone "$TOP/Library"
  roots_alone "$(dirname "$PLIST")"
  if [ -e "$PLACE" ] || [ -L "$PLACE" ]; then roots_alone "$PLACE"; fi
  if [ -e "$PLACE/messages-reader" ] && [ "$replace" != --replace ]; then
    fail "it is installed already and was left as it is. A new reader loses Full Disk Access: --replace as the last word does it"
  fi

  set -- -std=c11 -Wall -Wextra -Werror -O2 -fstack-protector-strong -D_FORTIFY_SOURCE=2 -fPIE
  "$CLANG" "$@" -o "$work/messages-reader" "$work/reader.c" -lsqlite3
  "$CLANG" "$@" -o "$work/allow-chats" "$work/allow.c"
  # ad hoc, with the hardened runtime: no library can be pushed into the reader and no other program can look into it
  "$CODESIGN" --force --sign - --identifier "$LABEL" --options runtime "$work/messages-reader"
  "$CODESIGN" --force --sign - --identifier com.agent-infra.allow-chats --options runtime "$work/allow-chats"
  plist "$user" "$uid" >"$work/plist"

  launchctl bootout "system/$LABEL" >/dev/null 2>&1 || true
  end=$((SECONDS + GONE_S))
  while launchctl print "system/$LABEL" >/dev/null 2>&1; do
    [ "$SECONDS" -lt "$end" ] || fail "the old reader does not stop: nothing was installed. Run this again in a minute"
    sleep 1
  done
  umask 022
  [ -d "$PLACE" ] || mkdir "$PLACE"
  put "$work/messages-reader" "$PLACE/messages-reader" 755
  put "$work/allow-chats" "$PLACE/allow-chats" 755
  put "$work/uninstall.sh" "$PLACE/uninstall" 755
  [ -e "$PLACE/allowed" ] || [ -L "$PLACE/allowed" ] || put /dev/null "$PLACE/allowed" 644
  rm -f "$PLACE/reader.log" # the user's, code words only
  put /dev/null "$PLACE/reader.log" 644
  chown "$uid" "$PLACE/reader.log"
  put "$work/plist" "$PLIST" 644
  launchctl bootstrap system "$PLIST" || fail "launchd did not take it: run it again with --replace as the last word"
  launchctl print "system/$LABEL" >/dev/null || fail "it is installed but not loaded"
  echo "Installed (version $("$PLACE/allow-chats" --version)). Now give Full Disk Access to exactly this file:"
  echo "  $PLACE/messages-reader"
}
main "$@"
exit 0
