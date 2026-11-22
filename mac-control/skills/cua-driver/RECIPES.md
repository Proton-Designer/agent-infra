# App recipes (verified on this Mac by `mac-control/bench/breadth.py`, 3/3 each)

Pattern for every recipe: **act on the fastest rung, then VERIFY with a different channel** (AppleScript, filesystem, or the page).
Only touch targets you created, pinned by `--title`/`--window` (an app that was already running is not yours: skip it). Close what you open; quit only apps you launched. Budgets are bytes the agent reads.

| App | Fast path | Verify | Traps |
|---|---|---|---|
| **Calculator** | `open -g -a Calculator`; `macctl do Calculator menu:View>Basic click:button:All Clear click:button:1 click:button:2 click:button:Multiply click:button:3 click:button:4 click:button:Equals` (~4 s, 260 B) | `macctl find Calculator 'Edit field'` shows `408` | ~0.4 s per click (driver side). Quit with `osascript -e 'tell application "Calculator" to quit'` and wait until `pgrep -x Calculator` is empty before relaunching. |
| **TextEdit** | `osascript -e 'tell application "TextEdit" to make new document'` (never launch bare: Open panel) then `macctl do TextEdit set:textarea::TEXT` | `osascript ... text of (first document whose name is NAME)` | `type:` inserts at the caret; `set:` replaces. Close by name (`close (first document whose name is X) saving no`), never `every document`. |
| **Finder** | `osascript -e 'tell application "Finder" to open (POSIX file "/path" as alias)'`; `macctl find Finder 'name1|name2'` | files appear/disappear as the filesystem changes: check with `ls` | Create/delete files with the shell, not the GUI. Close by window name. |
| **Notes** | AppleScript ONLY: `make new note with properties {name:T, body:"<div>T</div>"}`; `delete (every note whose name is T)`; T unique (`macctl-scratch-PID`) | read back `name of (first note whose name is T)`; after delete the container reads `missing value`/Recently Deleted | **Do not drive the Notes GUI**: its one window is Ayman's (title = folder, not the note; the sidebar lists his notes; measured 407 rows, a scratch note was not even in the first 400). `show` moves his selection. Never read/search outside your own T. |
| **Preview** | `open -g -a Preview /path/img.png`; `macctl windows Preview` (title = file name); `macctl find Preview 'Zoom|Share'` | window title appears | Close by name: `close (every window whose name is "img.png")`. |
| **Safari** | `osascript -e 'tell application "Safari" to make new document with properties {URL:"http://..."}'`; then `macctl do Safari set:textfield:Name:Ada click:button:Send expect:TEXT` | `expect:` + `macctl find Safari TEXT` | Window of a background-launched app has `is_on_screen:false` (macctl handles it). First read of a page is nearly empty (lazy web AX; `find` retries once). `do JavaScript` needs Safari's *Allow JavaScript from Apple Events* (Ayman's setting): do not rely on it. No CDP: no `web` verbs. |
| **Claude desktop app** | **Not driven.** Its windows hold Ayman's conversations (private) and typing in the composer can send. If a task truly needs the app's UI: it is Electron, so the driver's only route is `get_browser_state` -> `browser_requires_setup` -> `browser_prepare {allow_launch:true, profile:{mode:"isolated_new"}}`, a separate driver-owned COPY with no signed-in state and none of his conversations (BROWSER.md "Electron apps"); drive only that copy, by `--window` of its own pid. | page text via `macctl web`-style reads of that copy | **Not verified live** (needs a launch Ayman has not approved). AX tree is sparse and background wheel events are dropped: use `foreground_fallback`/`--fg` sparingly. Never read or quote his windows. |
| **Edge** | `macctl web open URL`, `web fill 'Label=value' ...`, `web click Q --expect TEXT`, `web scroll bottom` | `web expect TEXT` / `web find` | Driver-owned isolated profile, never Ayman's windows. Cold launch ~3-4 s, warm ~0.1 s/call: keep one session per task. `type=email` refuses replace (macctl recovers). Secrets print as lengths. |

### Edge: patterns that matter (all in the isolated profile, verified by `breadth.py`)
- One session per task: cold launch ~3-4 s, then ~0.1 s per call. `web open URL` once, then act.
- Login-style flows: values of password/token/code fields are masked in output (length only); URLs print without query. Use `open --persist` only when a login must survive, and end with `close --wipe`.
- After any click that should change the page use `--expect TEXT` (otherwise "sent, NOT verified"). Forms: `web fill 'Label=value'`; selects by visible label; checkboxes `=on|off`; scroll `bottom` then act on lower elements; iframes are included in `find`.
- Ayman's own Edge windows are never touched: the typed tools only attach to the driver-owned process; `page get_text` does not work while his Edge runs (macctl derives text from the semantic outline instead).

## Failure recovery
- `window_not_key` (typing/keys refused after ~1.7 s) -> add `--fg`, or use `set:`.
- `desktop busy` -> another controller holds the lock; wait, do not `cua-driver stop` unless stuck.
- `browser_route_unavailable` after repeated failed prepares -> `cua-driver stop` (launchd restarts it in ~1 s) clears the driver's circuit breaker.
- Empty `find` on a web view -> read again once (lazy accessibility), then `tree`.
- Windows of apps launched with `open -g` can be reported with tiny frames (e.g. 40x102) while hidden; the pixel path (`macctl px`) refuses with a clear message. Use the AX route.

## Transport
`cua-driver call` per command costs ~30-40 ms of process start; a long-lived MCP stdio session answers in ~12-18 ms (`bench/mcp_vs_cli.py`). Either way the per-step model round trip dwarfs it: batch steps (`macctl do`), not calls.
