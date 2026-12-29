#!/bin/bash
# Item 16 on a private Docker daemon: which containers come back after the daemon (Colima's VM) stops and starts?
# db: ready 3 s after it starts. auth: exits 1 when db is not ready at ITS start (GoTrue's behaviour in the log). rest: just runs.
set -u
R=${1:?dir of the private daemon}; export DOCKER_HOST=unix://$R/s.sock
up() { (dockerd --data-root $R/data --exec-root $R/exec --pidfile $R/pid -H $DOCKER_HOST --iptables=false --ip6tables=false --bridge=none >>$R/log 2>&1 &); for _ in $(seq 60); do docker info >/dev/null 2>&1 && return; sleep 0.5; done; echo "daemon did not start"; exit 1; }
down() { local p; p=$(cat $R/pid); kill -"$1" "$p"; while kill -0 "$p" 2>/dev/null; do sleep 0.2; done; if [ "$1" = KILL ]; then for s in $(pgrep -f "$R/exec"); do kill -KILL "$s" 2>/dev/null; done; sleep 1; rm -f $R/pid; fi; }
docker info >/dev/null 2>&1 || up
if ! docker image inspect mini >/dev/null 2>&1; then
  T=$(mktemp -d); mkdir -p $T/bin $T/shared $T/tmp
  for b in bash sleep rm touch; do f=$(type -P $b); cp $f $T/bin/; for l in $(ldd $f | grep -o '/[^ ]*'); do mkdir -p $T$(dirname $l); cp -L $l $T$l; done; done
  tar -C $T -c . | docker import - mini >/dev/null; rm -rf $T
fi
for policy in no unless-stopped; do for sig in TERM KILL; do
  docker rm -f db auth rest >/dev/null 2>&1; docker volume create shared-e2 >/dev/null
  docker run -d --name db --network none --restart $policy -v shared-e2:/shared mini /bin/bash -c '/bin/rm -f /shared/ready; /bin/sleep 3; /bin/touch /shared/ready; while :; do /bin/sleep 1; done' >/dev/null
  sleep 5
  docker run -d --name auth --network none --restart $policy -v shared-e2:/shared mini /bin/bash -c '/bin/sleep 1; [ -e /shared/ready ] || exit 1; while :; do /bin/sleep 1; done' >/dev/null
  docker run -d --name rest --network none --restart $policy mini /bin/bash -c 'while :; do /bin/sleep 1; done' >/dev/null
  sleep 1; before=$(docker ps --format '{{.Names}}' | sort | xargs)
  down $sig; rm -f $R/data/volumes/shared-e2/_data/ready; up; sleep 15  # the database is not ready when sign-in starts
  echo "policy=$policy daemon-stop=$sig | before: $before | 15 s after: $(docker ps --format '{{.Names}}' | sort | xargs) | auth restarts: $(docker inspect -f '{{.RestartCount}}' auth) exit: $(docker inspect -f '{{.State.ExitCode}}' auth)"
done; done
docker rm -f db auth rest >/dev/null 2>&1
