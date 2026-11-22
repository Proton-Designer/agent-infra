# Breadth bench (TASK-034 round 2, 2026-11-22)
`python3 mac-control/bench/breadth.py [--runs N] [--only a,b]`. Cua Driver 0.56.8, all through `macctl`; every task is verified
independently of macctl (AppleScript, the filesystem, or the page itself). Bytes = what the agent would read (stdout of every command).
Targets are created and closed by the bench (Calculator, a uniquely named TextEdit doc, a scratch Finder folder, a scratch Note it deletes,
a generated PNG in Preview, an isolated throwaway Edge profile, a Safari window); a local test page is served on 127.0.0.1:8765.

| task | runs | ok | p50 s | bytes (p50) | calls | note |
|---|---|---|---|---|---|---|
| calc | 3 | 3/3 | 4.10 | 263 | 6 | 12x34=408 |
| textedit | 3 | 3/3 | 1.76 | 291 | 6 | doc text verified via AppleScript |
| finder | 3 | 3/3 | 0.64 | 396 | 5 | scratch folder rows + live update verified |
| notes | 3 | 3/3 | 0.47 | 101 | 4 | note created, read, deleted (AppleScript; GUI not driven) |
| preview | 3 | 3/3 | 0.60 | 326 | 5 | image opened in Preview, window title + controls read |
| edge | 3 | 3/3 | 7.90 | 614 | 10 | form+select+checkbox+scroll+iframe verified in page |
| safari | 3 | 3/3 | 2.01 | 180 | 5 | Safari AX route: set field, click, expect text |

## What each row did
calc: View>Basic by menu path, All Clear, 12 x 34 = (8 clicks, one batch + one menu call), read 408. textedit: new doc via AppleScript, `set:` text via AX, read back via AppleScript. finder: open a scratch folder, read two rows, add a file, see it appear. notes: AppleScript create/read/delete (the Notes GUI was not driven). preview: image opened, window title + controls read. edge: open, fill 5 fields (select, checkbox, email), submit, scroll to bottom, click a button, click inside an iframe, each verified from the page. safari: AX route (no CDP): set field, click, expect text.

## Where time goes / findings
- Calculator is ~0.4 s per click inside the driver (8 clicks + menu = 4.1 s); nothing in our layer changes that (README TASK-030).
- Edge 7.9 s is dominated by launching a fresh isolated profile (~3-4 s each run, `isolated_new`); a warm session does form fill in ~2.8 s. Reuse the session within a task.
- Safari: a window of a background-launched app reports `is_on_screen:false` (macctl missed it before); WebKit exposes page content lazily, the first read of a fresh page is nearly empty (16 rows, then the form): `macctl find` now retries once.
- Browser driver refusals used to be reported as success by macctl (review B1). The real browser_type refuses `replace` on type=email with browser_action_unavailable; macctl now falls back to a plain insert and verifies.
- Not covered: Safari JS (needs "Allow JavaScript from Apple Events", Ayman's setting), the Notes/Preview GUIs beyond reading the window, drag-and-drop, file dialogs, multi-window apps.

## MCP transport vs CLI (round 3; `bench/mcp_vs_cli.py`, 20 runs, read-only calls on Calculator)


MCP session start (initialize): 21 ms (once per Claude Code session)

| operation | CLI p50 ms | MCP p50 ms | CLI p95 | MCP p95 |
|---|---|---|---|---|
| list_windows (one app) | 29 | 7 | 36 | 12 |
| get_window_state query, tree only | 32 | 18 | 74 | 20 |

Reading: a long-lived MCP stdio session saves ~25 ms per call (process start) but the model round trip per step dominates either way; batch steps. Not measured: MCP with a model in the loop, write actions over MCP.

## Re-run after the pinning fixes (round 4)
Only Calculator was re-run (the other apps were already open on the Mini and are not ours to drive in a bench): `calc 3/3, 4.11 s p50, 263 B`. TextEdit/Finder/Preview/Safari/Notes/Edge rows above are from before pinning (they ran against windows they created); they will be re-run when those apps are closed.
