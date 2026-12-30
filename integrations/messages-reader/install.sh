#!/bin/bash -p
# Installs the Messages reader, the one program on the Mac Mini that gets Full Disk Access, and the two programs that change
# which chats it reads: chats-helper for the console, allow-chats for Terminal (docs/board/MINI-SETUP.md E). By hand only: no
# deploy script calls it. It asks for the Messages password, typed twice, which the console asks for before a chat is added.
#
#   integrations/messages-reader/install.sh        changes nothing: prints the command to run, with this file's SHA-256
#
# HOW IT IS RUN. This folder belongs to the user, so any program of the user could change a file here just before sudo. The
# printed command therefore copies this one file to a folder of root's and goes on only when the copy has the SHA-256 that was
# reviewed. The copy holds the SHA-256 of every other file, takes copies of them too, and builds from those alone.
#
# What it makes, all root's and writable by nobody else: /Library/agent-infra-messages (the programs, uninstall, the list of
# allowed chats, the password's hash) and two plists in /Library/LaunchDaemons. The reader runs as the user, never as root;
# chats-helper runs as root.
# AN INSTALLED READER IS LEFT AS IT IS, so that Full Disk Access stays: everything beside it is made anew, and the password is
# chosen again (also how a forgotten one is replaced). Only --replace goes over the reader. A NEW READER LOSES FULL DISK ACCESS:
# it has to be given again. The list of allowed chats stays.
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
CHATS_LABEL=com.agent-infra.messages-chats
CHATS_PLIST=$TOP/Library/LaunchDaemons/$CHATS_LABEL.plist
GONE_S=25
SUMS="
f5089e2b5d5938b7fbfe1d8a99858c50f7836032a10b34b18dcd3bbd06878b59  locked.h
791504ae5afdaef51de034b134f31ab4ad472fe73f8abd3870aa8b14b637c2d7  list.h
d59f6aa1530a425c488421d58125583aecca56e9a37f6b91a1b134ac0b82aaa2  reader.c
46386f38949262f997c4c72237afa66cfa1f952ce86ff903f525042fd7030dbc  allow.c
f3f9b11ae8d12744f7b32b5b31d465cf170ebc159c9b65fee420f8b1f35659a0  chats.c
b5697a54b0b582437a47f65ff99c9f93877267bc5efd17e0b6bba7ff67063d97  uninstall.sh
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

chats_plist() {
  cat <<XML
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<!-- The helper behind the console's chat list. It runs as root, started by launchd when somebody connects: the socket is in
     root's folder and only the user may open it. -->
<plist version="1.0">
<dict>
  <key>Label</key><string>$CHATS_LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$PLACE/chats-helper</string></array>
  <key>Sockets</key>
  <dict>
    <key>Chats</key>
    <dict>
      <key>SockPathName</key><string>$PLACE/chats.sock</string>
      <key>SockPathOwner</key><integer>$1</integer>
      <key>SockPathMode</key><integer>384</integer>
    </dict>
  </dict>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>$PLACE/chats.log</string>
  <key>StandardErrorPath</key><string>$PLACE/chats.log</string>
</dict>
</plist>
XML
}

# stops a daemon and waits until it is gone
stop() {
  local end
  launchctl bootout "system/$1" >/dev/null 2>&1 || true
  end=$((SECONDS + GONE_S))
  while launchctl print "system/$1" >/dev/null 2>&1; do
    [ "$SECONDS" -lt "$end" ] || fail "$1 does not stop: nothing was installed. Run this again in a minute"
    sleep 1
  done
}

start() {
  launchctl bootstrap system "$1" || fail "launchd did not take $2: run the same command again"
  launchctl print "system/$2" >/dev/null || fail "$2 is installed but not loaded"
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
  local from="${1:-}" replace="${2:-}" name sum user uid keep=""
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
  if [ -e "$PLACE/messages-reader" ] && [ "$replace" != --replace ]; then keep=1; fi

  set -- -std=c11 -Wall -Wextra -Werror -O2 -fstack-protector-strong -D_FORTIFY_SOURCE=2 -fPIE
  [ -n "$keep" ] || "$CLANG" "$@" -o "$work/messages-reader" "$work/reader.c" -lsqlite3
  "$CLANG" "$@" -o "$work/allow-chats" "$work/allow.c"
  "$CLANG" "$@" -o "$work/chats-helper" "$work/chats.c"
  # ad hoc, with the hardened runtime: no library can be pushed into a program and no other program can look into it
  [ -n "$keep" ] || "$CODESIGN" --force --sign - --identifier "$LABEL" --options runtime "$work/messages-reader"
  "$CODESIGN" --force --sign - --identifier com.agent-infra.allow-chats --options runtime "$work/allow-chats"
  "$CODESIGN" --force --sign - --identifier "$CHATS_LABEL" --options runtime "$work/chats-helper"
  plist "$user" "$uid" >"$work/plist"
  chats_plist "$uid" >"$work/chats-plist"

  umask 022
  [ -d "$PLACE" ] || mkdir "$PLACE"
  # before anything is stopped or replaced: without a password nothing changes
  "$work/chats-helper" set-password || fail "no password was set, so nothing was installed: run the same command again"

  stop "$CHATS_LABEL"
  [ -n "$keep" ] || stop "$LABEL"
  [ -n "$keep" ] || put "$work/messages-reader" "$PLACE/messages-reader" 755
  put "$work/allow-chats" "$PLACE/allow-chats" 755
  put "$work/chats-helper" "$PLACE/chats-helper" 755
  put "$work/uninstall.sh" "$PLACE/uninstall" 755
  [ -e "$PLACE/allowed" ] || [ -L "$PLACE/allowed" ] || put /dev/null "$PLACE/allowed" 644
  rm -f "$PLACE/chats.log"
  put /dev/null "$PLACE/chats.log" 644
  if [ -z "$keep" ]; then
    rm -f "$PLACE/reader.log" # the user's, code words only
    put /dev/null "$PLACE/reader.log" 644
    chown "$uid" "$PLACE/reader.log"
    put "$work/plist" "$PLIST" 644
    start "$PLIST" "$LABEL"
  elif ! launchctl print "system/$LABEL" >/dev/null 2>&1; then
    start "$PLIST" "$LABEL"
  fi
  put "$work/chats-plist" "$CHATS_PLIST" 644
  start "$CHATS_PLIST" "$CHATS_LABEL"

  echo "Installed (version $("$PLACE/allow-chats" --version)). Chats are chosen in the console: Settings > iMessage group chats."
  if [ -n "$keep" ]; then
    echo "The Messages reader was left as it is: Full Disk Access stays."
  else
    echo "Now give Full Disk Access to exactly this file:"
    echo "  $PLACE/messages-reader"
  fi
}
main "$@"
exit 0
