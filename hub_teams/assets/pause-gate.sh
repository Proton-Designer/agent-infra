#!/usr/bin/env bash
# PreToolUse hook: while the PAUSE file exists, deny every real-work tool call.
# Exemptions (so a pause can be handed off and lifted without a deadlock):
#  - Write/Edit to files inside the PAUSE file's own directory (RESUME_PLAN.md, LOG.md)
#  - the hub tools a paused team needs to be told to continue and to answer (TASK-196): mcp__hub__resume_team, mcp__hub__send,
#    mcp__hub__read_inbox, mcp__hub__wait_for_message, by EXACT tool name (the launcher wires the hub server as "hub"). The hub itself
#    refuses resume_team for anyone but the team's lead (or the owner), so the exemption gives a member nothing.
#  - a Bash command that only removes the PAUSE file and/or its lock (the resume step), with
#    rm / rm -f / rm -rf / rmdir, in one command or several joined by ; && ||
# Paths are compared as REAL paths (symlinks resolved, on-disk case) and case-insensitively, so
# "/Users/x/dev/proj/..." and "/Users/x/Dev/Proj/..." are the same directory on
# macOS's case-insensitive filesystem. (Learned the hard way: the hook was wired with a lowercase
# path, the lead used the on-disk case, and a plain string match denied both the RESUME_PLAN write
# and the documented `rm -rf PAUSE PAUSE.lock` resume step.)
# Shell variables in commands are NOT expanded by the hook: write literal absolute paths.
# Pass the path explicitly when wiring the hook: OVERNIGHT_PAUSE_FILE=/abs/run-dir/PAUSE
# Run `pause-gate.sh --self-test` during setup: it checks every exemption and every denial.
set -f

lc() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }
# Canonical directory path (real path, on-disk case), lowercased. Falls back to the literal path
# when the directory does not exist.
canon_dir_lc() {
  local d="$1" c
  if c=$(cd "$d" 2>/dev/null && pwd -P); then lc "$c"; else lc "$d"; fi
}

gate() { # $1 = pause file; reads the hook JSON on stdin; prints a deny decision or nothing
  local pause_file="$1" input run_dir file cmd ok tok t base tool
  [ -f "$pause_file" ] || return 0

  input="$(cat)"
  tool=$(printf '%s' "$input" | jq -r '.tool_name // empty' 2>/dev/null)
  # the hub server is `hub` for a launcher-wired member and `plugin:agent-hub:hub` (tools mcp__plugin_agent-hub_hub__*) when the plugin carries it
  case "$tool" in mcp__hub__resume_team | mcp__hub__send | mcp__hub__read_inbox | mcp__hub__wait_for_message | mcp__plugin_agent-hub_hub__resume_team | mcp__plugin_agent-hub_hub__send | mcp__plugin_agent-hub_hub__read_inbox | mcp__plugin_agent-hub_hub__wait_for_message) return 0 ;; esac
  run_dir=$(canon_dir_lc "$(dirname "$pause_file")")
  file=$(printf '%s' "$input" | jq -r '.tool_input.file_path // empty' 2>/dev/null)
  cmd=$(printf '%s' "$input" | jq -r '.tool_input.command // empty' 2>/dev/null)

  if [ -n "$file" ]; then
    case "$(canon_dir_lc "$(dirname "$file")")/" in "$run_dir"/*) return 0 ;; esac
  fi

  if [ -n "$cmd" ]; then
    ok=1
    for tok in $(printf '%s' "$cmd" | sed -E 's/(\|\||&&|;)/ /g'); do
      t=${tok//\"/}; t=${t//\'/}
      case "$t" in
        rm|rmdir|-f|-r|-rf|-fr|-d) ;;
        /*)
          base=$(lc "$(basename "$t")")
          if [ "$(canon_dir_lc "$(dirname "$t")")" = "$run_dir" ] &&
             { [ "$base" = pause ] || [ "$base" = pause.lock ]; }; then :; else ok=0; fi ;;
        *) ok=0 ;;
      esac
    done
    [ "$ok" = 1 ] && return 0
  fi

  jq -n '{
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      permissionDecision: "deny",
      permissionDecisionReason: "Session usage gate is active (5h window >=95%). Do not retry. Write your current state with the Write tool to RESUME_PLAN-<your-name>.md in the run folder (the lead uses RESUME_PLAN-lead.md) and end your turn."
    }
  }'
}

self_test() {
  local tmp dir lower pass=0 fail=0
  tmp=$(mktemp -d); dir="$tmp/Run-Dir"; mkdir -p "$dir"; : > "$dir/PAUSE"; mkdir "$dir/PAUSE.lock"
  lower="$tmp/run-dir"   # same directory, different case (case-insensitive FS)
  check() { # $1 name, $2 expected allow|deny, $3 json
    local out got
    out=$(printf '%s' "$3" | gate "$dir/PAUSE")
    if printf '%s' "$out" | grep -q '"deny"'; then got=deny; else got=allow; fi
    if [ "$got" = "$2" ]; then pass=$((pass + 1)); echo "PASS $1"; else fail=$((fail + 1)); echo "FAIL $1 (expected $2, got $got)"; fi
  }
  check "write RESUME_PLAN in run dir"              allow "{\"tool_input\":{\"file_path\":\"$dir/RESUME_PLAN-lead.md\"}}"
  check "write RESUME_PLAN, other path case"        allow "{\"tool_input\":{\"file_path\":\"$lower/RESUME_PLAN-lead.md\"}}"
  check "rm -rf PAUSE PAUSE.lock in one command"    allow "{\"tool_input\":{\"command\":\"rm -rf $dir/PAUSE $dir/PAUSE.lock\"}}"
  check "rm + rmdir, other path case, quoted"       allow "{\"tool_input\":{\"command\":\"rm -f \\\"$lower/PAUSE\\\" && rmdir \\\"$lower/PAUSE.lock\\\"\"}}"
  check "write outside the run dir"                 deny  "{\"tool_input\":{\"file_path\":\"$tmp/elsewhere.md\"}}"
  check "ordinary bash command"                     deny  "{\"tool_input\":{\"command\":\"ls -la\"}}"
  check "rm PAUSE chained with other work"          deny  "{\"tool_input\":{\"command\":\"rm -f $dir/PAUSE && git status\"}}"
  check "rm a different file in the run dir"        deny  "{\"tool_input\":{\"command\":\"rm -f $dir/LOG.md\"}}"
  check "agent spawn (no file, no command)"         deny  "{\"tool_input\":{\"prompt\":\"do work\"}}"
  for t in resume_team send read_inbox wait_for_message; do
    check "paused: hub tool $t is allowed"          allow "{\"tool_name\":\"mcp__hub__$t\",\"tool_input\":{}}"
  done
  check "paused: pause_team is not exempt"          deny  "{\"tool_name\":\"mcp__hub__pause_team\",\"tool_input\":{}}"
  check "paused: team_post is not exempt"           deny  "{\"tool_name\":\"mcp__hub__team_post\",\"tool_input\":{}}"
  check "paused: add_pipeline_task is not exempt"   deny  "{\"tool_name\":\"mcp__hub__add_pipeline_task\",\"tool_input\":{}}"
  check "paused: another server's resume_team"      deny  "{\"tool_name\":\"mcp__other__resume_team\",\"tool_input\":{}}"
  check "paused: a longer name is not a match"      deny  "{\"tool_name\":\"mcp__hub__resume_team_all\",\"tool_input\":{}}"
  for t in resume_team send read_inbox wait_for_message; do
    check "paused: plugin hub tool $t is allowed"   allow "{\"tool_name\":\"mcp__plugin_agent-hub_hub__$t\",\"tool_input\":{}}"
  done
  check "paused: plugin pause_team is not exempt"   deny  "{\"tool_name\":\"mcp__plugin_agent-hub_hub__pause_team\",\"tool_input\":{}}"
  check "paused: Bash named like a hub tool input"  deny  "{\"tool_name\":\"Bash\",\"tool_input\":{\"command\":\"mcp__hub__send\"}}"
  rm -f "$dir/PAUSE"
  check "no PAUSE file -> everything allowed"       allow "{\"tool_input\":{\"command\":\"ls -la\"}}"
  rm -rf "$tmp"
  echo "pause-gate self-test: $pass passed, $fail failed"
  [ "$fail" = 0 ]
}

if [ "$1" = "--self-test" ]; then self_test; exit $?; fi
gate "${OVERNIGHT_PAUSE_FILE:-$SESSION_DIR/PAUSE}"
exit 0
