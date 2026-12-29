# Repro tests for the issue log (Sage)
Copies, not part of the suite: **don't merge this branch**, the files here would not pass lint and most fail on purpose. A test says what SHOULD hold, so a failure is the fault.

Run: `cp -r docs/investigations/2026-12-29-sage/repro/<LETTER>/tests/. tests/` in a scratch worktree of main, then the command in the table. Counts are on main 14d4389b, Linux.

| Log item | Files | On main 14d4389b |
|---|---|---|
| 1, 2, 7 | A/tests/delivery/test_repro_A_received.py | 21 fail |
| 4 | A/tests/messages/test_repro_A_send_only.py | 3 fail |
| 5 | B/tests/public/test_repro_B_oauth.py, test_review_2_oauth.py | 10 and 2 fail |
| 6 | B/tests/delivery/test_repro_B_doorbell.py | 11 fail |
| 8, 9 | B/tests/public/test_repro_B_connector.py, test_review_2_{connector,audit_blind,room_404}.py | 17 and 1 fail |
| 10 | C/tests/teams/test_repro_C_10_owner_pushes.py | 11 fail |
| 11 | C/tests/board/test_repro_C_11_same_event.py | 2 fail |
| 12a | C/tests/delivery/test_repro_C_12_counters.py | 7 fail |
| 12a, the reported case | C/tests/claude_code/test_repro_C_12_for_you_hook.py | **no longer fails**: the waiter rings on the peek count since 70cf7047 |
| 12b | C/tests/teams/test_repro_C_12_forgotten.py | 7 fail |
| 3 | D/tests/test_repro_D_evidence.py | 38 fail |
| 13 | D/tests/test_repro_D_typing.py (merge with his typing), test_review_3_typing.py (the one-command design against random typing; its failing tests show why "type, re-read, Enter" is not enough) | 8 and 2 fail |
| 17 | D/tests/test_review_3_ps.py | passes: shows that pytest's own COLUMNS=80 cuts `ps` |
| 14 | E/tests/test_repro_E_curtain.py, test_review_3_curtain.py | 8 and 1 fail |
| 15 | E/tests/test_repro_E_jobs.py, test_review_3_jobs.py; E/tests/repro_E/queue_sim.py (a model, `uv run python`) | 6 and 1 fail |
| 16 | E/tests/repro_E/restart_policy.sh <empty dir> (needs Docker) | shows the missing restart rule |
| 18 | E/tests/test_repro_E_vitals.py | 5 fail |
| 19 | F/tests/teams/test_repro_F_{pipeline,more,matrix}.py | 27, 7 and 0 fail (matrix prints the table with `-s`) |
| 20 | G/tests/delivery/test_repro_G_librarian_path.py, G/tests/facts/test_repro_G_brain_gap.py | pass: they describe the fault |
| 21 | G/tests/delivery/test_repro_G_{alive,wanted}.py, G/tests/items/test_repro_G_quiet_push.py, test_review_2_quiet.py, G/tests/scripts/test_repro_G_heartbeat.py | wanted: 3 fail, review: 3 fail, the rest describe the fault |

Some expectations were corrected by the reviews (review-1..4.md), above all in A (1h, 4b, 4c, 7g, 7h) and E (running under memory pressure after 20 minutes: not shown to be safe, see review-3.md).
