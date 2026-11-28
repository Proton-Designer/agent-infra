#!/usr/bin/env bash
# Mirror one team-board move into the hub's team pipeline (TASK-188), for file-board harnesses (overnight-session): one line per move.
#   scripts/team-task.sh add   <team> "<title>" [assignee] [priority]   -> prints the new task id
#   scripts/team-task.sh stage <task-id> in_progress|review|complete ["note"]
#   scripts/team-task.sh block <task-id> <agent|team|ayman> <on-id> "<reason>"
#   scripts/team-task.sh done  <task-id> ["note"]                      (= stage complete)
# Auth = the CALLER'S own hub token, read from the Keychain item $TEAM_TASK_TOKEN_ITEM (default agent-hub-$TEAM_TASK_AGENT; the account is this
# machine's name like the hub hook) or from $HUB_TOKEN. It is never printed and never put on a command line. HUB_URL defaults to the local hub.
set -euo pipefail
URL="${HUB_URL:-http://127.0.0.1:8700}"
URL="${URL%/mcp}"; URL="${URL%/}"
die() { echo "team-task: $*" >&2; exit 2; }
token() {
  if [ -n "${HUB_TOKEN:-}" ]; then printf '%s' "$HUB_TOKEN"; return; fi
  local item="${TEAM_TASK_TOKEN_ITEM:-}"
  [ -z "$item" ] && [ -n "${TEAM_TASK_AGENT:-}" ] && item="agent-hub-${TEAM_TASK_AGENT}"
  [ -n "$item" ] || die "set HUB_TOKEN, or TEAM_TASK_AGENT (Keychain item agent-hub-<agent>) or TEAM_TASK_TOKEN_ITEM"
  security find-generic-password -a "${TEAM_TASK_ACCOUNT:-$("$([ -x /usr/sbin/scutil ] && echo /usr/sbin/scutil || echo scutil)" --get LocalHostName 2>/dev/null || hostname -s)}" -s "$item" -w 2>/dev/null || die "no Keychain item $item"
}
# python builds the JSON body from argv (no shell quoting hazards) and does the request; the token comes in on stdin, not argv
call() { # call METHOD PATH JSON
  token | python3 -c '
import json, os, sys, urllib.request, urllib.error
method, path, body = sys.argv[1:4]
tok = sys.stdin.read().strip()
req = urllib.request.Request(os.environ["TT_URL"] + path, data=body.encode() if body else None, method=method)
req.add_header("Authorization", "Bearer " + tok); req.add_header("Content-Type", "application/json")
try:
    with urllib.request.urlopen(req, timeout=15) as r: out = r.read().decode()
except urllib.error.HTTPError as e:
    sys.stderr.write("team-task: hub said %s %s\n" % (e.code, e.read().decode()[:300])); sys.exit(1)
except Exception as e:
    sys.stderr.write("team-task: %s\n" % type(e).__name__); sys.exit(1)
print(out)' "$1" "$2" "$3"
}
export TT_URL="$URL"
jq_str() { python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$1"; }
cmd="${1:-}"; shift || true
case "$cmd" in
  add)
    [ $# -ge 2 ] || die "add <team> \"<title>\" [assignee] [priority] [directive-id]"
    team="$1"; title="$2"; asg="${3:-${TEAM_TASK_AGENT:-}}"; pri="${4:-}"; dir="${5:-}"
    body=$(python3 -c 'import json,sys; t,a,p,g=sys.argv[1:5]; d={"title":t}; d.update({"assignee":a} if a else {}); d.update({"priority":p} if p else {}); d.update({"directive_id":g} if g else {}); print(json.dumps(d))' "$title" "$asg" "$pri" "$dir")
    call POST "/v1/teams/$team/tasks" "$body" | python3 -c 'import json,sys; r=json.load(sys.stdin); print(r["id"]); n=r.get("directive_note"); n and print("team-task: "+n, file=sys.stderr)' ;;
  stage)
    [ $# -ge 2 ] || die "stage <task-id> in_progress|review|complete [note]"
    body=$(python3 -c 'import json,sys; d={"stage":sys.argv[1]}; d.update({"note":sys.argv[2]} if len(sys.argv)>2 and sys.argv[2] else {}); print(json.dumps(d))' "$2" "${3:-}")
    call PUT "/v1/tasks/$1/stage" "$body" >/dev/null && echo "ok $1 -> $2" ;;
  done)
    [ $# -ge 1 ] || die "done <task-id> [note]"
    body=$(python3 -c 'import json,sys; d={"stage":"complete"}; d.update({"note":sys.argv[1]} if sys.argv[1] else {}); print(json.dumps(d))' "${2:-}")
    call PUT "/v1/tasks/$1/stage" "$body" >/dev/null && echo "ok $1 -> complete" ;;
  block)
    [ $# -ge 4 ] || die "block <task-id> <agent|team|ayman> <on-id> \"<reason>\""
    body=$(python3 -c 'import json,sys; print(json.dumps({"on_kind":sys.argv[1],"on_id":sys.argv[2],"reason":sys.argv[3]}))' "$2" "$3" "$4")
    call POST "/v1/tasks/$1/block" "$body" >/dev/null && echo "ok $1 blocked" ;;
  *) die "usage: add|stage|block|done (see the header of this file)" ;;
esac
