"""Every function of the hub that reads outside `write()` and writes afterwards, and why that is safe. A read outside shows the state
before a write that is still open (hub/db/conn.py), so what is decided on it may be over by the time it is acted on. A new function
like that must decide inside its write (or by a unique key, or a conditional UPDATE and its rowcount) and be listed here with how.
What a function reads through a helper is not seen by this list: tests/db/test_read_then_act.py and the `at_once` tests run those."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# how a function on the list is kept right
AGAIN = "looks again inside the write, or its write only fits what was read (WHERE, rowcount, unique key)"
LOOP = "one loop runs it, one pass at a time, and nobody else decides on that value"
LOCK = "one at a time by a lock of the process, and the send is keyed, so a crash between does not repeat it"
FIXED = "what it decides on never changes once it is there"
LATEST = "it writes a record, or a value of which the latest is right: twice or a moment late does no harm"

READS_BEFORE_WRITES = {
    AGAIN: """
        agents/brain_defaults.py:sync agents/passport.py:backfill auth/rotation.py:check_rotation
        agents/personas_requests.py:_name,ask,decide,lapse
        console/blocker_pass.py:_escalate,_attempt,says_waiting,settle,sort_one,unconfirmed
        console/service.py:mark_test_dms_read collectors/loop.py:_purge delivery/ladder.py:_fast_track,sweep,_rearm,collect_doorbells
        delivery/librarian.py:check_librarian delivery/presence.py:sweep_stale delivery/quota.py:release
        delivery/digest.py:post_daily delivery/reaper.py:reap_once delivery/signed_out.py:lapse delivery/tasks.py:_update delivery/wake.py:_take facts/card.py:serve
        machines/vitals.py:sweep_services
        facts/service.py:settle facts/watch.py:sweep gates/recorder.py:sweep,_tell mcp/tool_lists.py:news
        messages/attachments.py:save_upload,sweep_pending messages/attention.py:release messages/forward.py:opened messages/reactions.py:toggle
        messages/roles.py:sweep oauth/service.py:poll,redeem_code,refresh oauth/identity.py:split_shared os/pin.py:check owners/service.py:tick
        items/sender.py:tick,_look_up,_withdraw
        rooms/service.py:ensure_dm rules/hygiene.py:_mark_merged,apply_refs rules/service.py:refresh_notices
        scratch/service.py:turn
        sorter/service.py:_fetch,_read,_reclaim,_take,clean
        teams/ask_owner.py:answer,deliver teams/backup_told.py:sweep teams/binding.py:commit teams/blocked_clock.py:sweep
        teams/coverage.py:_expire,archive_dead teams/delivery.py:sweep,_tick,_ping,opened_message teams/derive.py:_park,chase_reviewers
        teams/directive_files.py:purge teams/directives.py:assign_waiting teams/discipline.py:sweep
        teams/forgotten.py:_tell_backlog teams/ledger.py:add teams/pipeline.py:add_task,set_parent,_send_voice,notify_blocker
        teams/pipeline.py:block_task,unblock_task,set_priority teams/sleep.py:tell_loud teams/provision.py:expire_stale,sweep_silent teams/reports.py:remind_overdue
        messages/breaks.py:ring_due teams/service.py:create_team teams/truth.py:_follow_rebases
        domains/service.py:ensure_seeded teams/leftovers.py:_drill,_settle
        teams/refusals.py:_block""",
    LOOP: """
        machines/vitals.py:sweep
        board.py:clean,replies bridges/email_bridge.py:flush,poll_once,_handle collectors/calendar.py:run_once
        collectors/gmail.py:run_once collectors/loop.py:_switch delivery/wake.py:on_message
        machines/lessons.py:look sources/drive.py:run_once sources/imessage.py:run_once
        teams/coverage.py:_dead_twice,switched_on teams/truth.py:sweep teams/scope.py:sweep db/migrate.py:migrate""",
    LOCK: "messages/roles.py:_deliver teams/delivery.py:send_pending teams/reports.py:send_pending",
    FIXED: """
        agents/muse.py:setup agents/passport.py:register_self agents/service.py:set_wake_for
        console/retention.py:purge_redteam_dms messages/attachments.py:copy_over gates/service.py:set_mode oauth/service.py:revoke_connection
        teams/service.py:delete_link teams/files.py:delete_file teams/directives.py:archive_directive teams/refusals.py:_hang""",
    LATEST: """
        scratch/service.py:_not_running
        agents/personas_fields.py:note auth/deps.py:authenticate_token auth/router.py:introspect console/home.py:done console/home_page.py:command
        dashboard/router.py:do_assign messages/attachments.py:open_for messages/service.py:history
        oauth/service.py:create_request rooms/service.py:leave rules/service.py:hold_wake,loaded
        teams/blocking.py:unlinked_merge teams/cards.py:decide_card teams/cloud_members.py:restart teams/directives.py:assign_directive
        teams/service.py:lead_lifecycle teams/derive.py:_record trust/api.py:mark""",
}


def listed() -> dict[str, str]:
    out: dict[str, str] = {}
    for how, places in READS_BEFORE_WRITES.items():
        for place in places.split():
            path, names = place.split(":")
            for name in names.split(","):
                assert f"{path}:{name}" not in out, f"{path}:{name} is listed twice"
                out[f"{path}:{name}"] = how
    return out


def _is_write(node: ast.AsyncWith) -> bool:
    return any(
        isinstance(call := item.context_expr, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "write"
        for item in node.items
    )


def reads_before_writes(function: ast.AsyncFunctionDef) -> bool:
    reads: list[int] = []
    writes: list[int] = []

    def walk(node: ast.AST, inside: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            within = inside
            if isinstance(child, ast.AsyncWith) and _is_write(child):
                writes.append(child.lineno)
                within = True
            if (
                not inside
                and isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr in ("fetchone", "fetchall")
                and ast.unparse(child.func.value).endswith("db")
            ):
                reads.append(child.lineno)
            walk(child, within)

    walk(function, False)
    return any(read < write for read in reads for write in writes)


@pytest.mark.guard
def test_every_function_that_reads_before_it_writes_says_how_that_is_safe():
    found = {
        f"{path.relative_to(ROOT / 'hub').as_posix()}:{node.name}"
        for path in sorted((ROOT / "hub").rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.AsyncFunctionDef) and reads_before_writes(node)
    }
    known = set(listed())
    assert found == known, (
        f"new: {sorted(found - known)}: decide inside the write (see the top of this file), then say here how;"
        f" gone: {sorted(known - found)}: take them off the list"
    )
