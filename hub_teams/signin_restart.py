"""SIGNIN-FROM-HUB: after a new sign-in, the agents of that account whose last turn failed on the old login are started again
and rung once. A running claude keeps the login it started with. Never a busy one, never one with text in its box; one that
needed it and could not be started is named (`not back`). An agent whose login never failed is left alone.

Team members (the adopted team's too) resume their own conversation. The librarian is started by its own script, which takes
a fresh conversation after a replaced login. Jarvis' orchestrator starts a new conversation every time (its start hook loads
its memory and open tasks): its session is ended, its own supervisor starts it again, and it counts as back only once a turn
of it has worked. That takes a while, so it is looked at from the main loop until it is known (`Later`)."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hub_teams import accounts, dialogs, identity, launcher, policies

if TYPE_CHECKING:
    from hub_teams.spec import Member, TeamSpec
    from hub_teams.supervisor import TeamSupervisor

LIBRARIAN = "librarian"
JARVIS = "jarvis-orch"
RING_TRIES, RING_GAP_S = 10, 3.0  # a fresh session needs a moment before it takes a line
JARVIS_SERVICE = "com.jarvis.orchestrator"  # the LaunchAgent that keeps its tmux session up
JARVIS_WAIT_S = 240.0  # its supervisor looks every 15 s, may back off after crashes, then answers the start dialogs
SAY_JARVIS_BACK = "Jarvis was restarted with a new conversation."
SAY_JARVIS_OUT = "Jarvis was restarted but is still signed out."
SAY_JARVIS_UNSEEN = "Jarvis was restarted but has not been seen working yet."
SAY_JARVIS_LEFT = "Jarvis was not restarted: {why}."
# what became of it, once known: (back, not back, a sentence for the page); None = look again shortly
Later = Callable[[], "tuple[list[str], list[str], str] | None"]


def account_of(transcript: Path) -> str:
    """`<config folder>/projects/<project>/<session>.jsonl`: the folder says which account the session runs under."""
    folder = transcript.parents[2].name
    return accounts.MAIN if folder == ".claude" else folder.lstrip(".")


def _last_turn(transcript: Path | None) -> tuple[str, float] | None:
    """(its error or "", when) of the session's last reply; None when there is none to read. A reply that only says the API
    failed for another reason is "api"."""
    if transcript is None:
        return None
    try:
        with transcript.open("rb") as f:
            f.seek(max(0, transcript.stat().st_size - 256_000))
            tail = f.read().decode(errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(tail):
        try:
            row = json.loads(line)
            if row.get("type") != "assistant" or row.get("isSidechain"):
                continue
            at = datetime.fromisoformat(str(row["timestamp"]).replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, AttributeError):
            continue
        if row.get("error") == "authentication_failed":
            return "authentication_failed", at
        return "api" if row.get("isApiErrorMessage") else "", at
    return None


def failed_at(transcript: Path | None) -> float | None:
    """When the last turn failed on the login; None when it did not."""
    turn = _last_turn(transcript)
    return turn[1] if turn and turn[0] == "authentication_failed" else None


def restart(
    sup: TeamSupervisor,
    label: str,
    run: Callable[..., Any] = subprocess.run,
) -> tuple[list[str], list[str], Later | None]:
    back: list[str] = []
    not_back: list[str] = []
    for slug in sup.reg.slugs():
        loaded = sup.reg.load(slug)
        if loaded is None or loaded[1] not in ("running", "paused"):
            continue
        spec, status = loaded
        for m in spec.members:
            try:
                ok = _member(sup, spec, status, m, label)
            except Exception as e:  # noqa: BLE001  one member must not cost the others theirs
                sup.log("signin_restart_failed", team=slug, member=m.agent_id, error=type(e).__name__)  # fmt: skip
                ok = False
            if ok is not None:
                (back if ok else not_back).append(m.agent_id)
    try:
        ok = _librarian(sup, label, run)
    except Exception as e:  # noqa: BLE001
        sup.log("signin_restart_failed", member=LIBRARIAN, error=type(e).__name__)
        ok = False
    if ok is not None:
        (back if ok else not_back).append(LIBRARIAN)
    try:
        later = _jarvis(sup, label, run)
    except Exception as e:  # noqa: BLE001
        sup.log("signin_restart_failed", member=JARVIS, error=type(e).__name__)
        not_back.append(JARVIS)
        later = None
    return back, not_back, later


def _member(sup: TeamSupervisor, spec: TeamSpec, status: str, m: Member, label: str) -> bool | None:
    """True = back, False = needed it and was not started, None = not this one's business."""
    mem = sup.reg.memory(spec.slug)
    if m.agent_id in mem.get("stopped_members", []) or m.agent_id in mem.get("asleep", {}):
        return None  # RM-6: a sleeper starts with the new login when it is opened
    record = identity.read_record(launcher.member_dir(spec, m))
    sid = str(record.get("session_id") or m.session_id or "")
    transcript = sup._transcript(sid) if sid else None
    if transcript is None:
        return None
    own = account_of(transcript) if spec.observed(m) else spec.policies.claude_account
    failed = failed_at(transcript) if own == label else None
    if failed is None:
        return None
    watch = getattr(sup, "signin_watch", None)  # one restart per renewal (signin_watch)
    if watch and (verdict := watch.may(sup, m.agent_id, label, failed)) != "go":
        return False if verdict == "again" else None
    if status != "running" or mem.get("paused") or sup._held(spec) or m.agent_id in mem.get("ops", {}):  # fmt: skip
        return False
    if sup.unseen(spec):
        return False  # its tmux server cannot be seen: a start now would be a second one
    up = sup.t.has_session(spec.tmux_session) and m.window in sup.t.windows(spec.tmux_session)
    if up and not sup._free_to_type(spec, m):
        return False
    procs = sup.procs()
    proc = sup._proc(spec, m, procs) if up else None
    if sup._session_in_use(spec, m, sid, procs, own_pid=proc.pid if proc else None, transcript_too=False):  # fmt: skip
        return False
    now = sup.clock()
    sup._remember_failed(
        spec, m, mem, sid, now
    )  # a prompt of a person's that failed is typed again
    mem.setdefault("login_relaunch", {})[m.agent_id] = now
    sup.reg.save_memory(spec.slug, mem)
    if spec.observed(m) and not sup.launcher.token_available(spec, m):
        return False
    if watch:
        watch.ledger.did(m.agent_id, label, spec.slug)
    if spec.observed(m):
        ok = sup.launcher.restore_member(spec, m, sid)
    else:
        ok = sup.launcher.start_member(spec, replace(m, session_id=sid))
    ok = ok and sup.launcher.settle_member(spec, m)
    sup.log("signin_restart", team=spec.slug, member=m.agent_id, ok=ok)
    if ok:
        from hub_teams.supervisor import DOORBELL_TEXT

        sup._tell(spec, m, DOORBELL_TEXT)  # kept and typed later if it cannot go now
    return ok


def _newest(service: str) -> Path | None:
    """The newest transcript of an always-on agent, in the config folder it runs under."""
    folder = accounts.folder(service) or Path.home() / ".claude"
    home = Path.home() / accounts.HOMES[service]
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(home))  # how Claude Code names a project's folder
    found = list((folder / "projects" / slug).glob("*.jsonl"))
    return max(found, key=lambda p: p.stat().st_mtime) if found else None


def _stopped(service: str, label: str) -> float | None:
    """When it stopped on the login, if it runs under this account and its last turn failed so."""
    folder = accounts.folder(service)
    own = folder.name.lstrip(".") if folder and folder.name != ".claude" else accounts.MAIN
    return failed_at(_newest(service)) if own == label else None


def _in_use(sup: TeamSupervisor, session: str) -> str:
    """Why a single-window session must not be ended now; "" when it may."""
    pane = sup.t.session_pane(session, 40, styled=True)
    plain = identity.ANSI_RE.sub("", identity.without_dim(pane))
    if policies.pane_busy(plain) or policies.pane_compacting(plain):
        return "it is busy"
    if dialogs.showing_dialog(plain):
        return "it waits at a dialog"
    return "" if identity.input_is_empty(pane) else "something is typed in its box"


def _librarian(sup: TeamSupervisor, label: str, run: Callable[..., Any]) -> bool | None:
    if (failed := _stopped(LIBRARIAN, label)) is None or not sup.t.has_session(LIBRARIAN):
        return None  # no session: someone stopped it, or its own watchdog is about to start it
    watch = getattr(sup, "signin_watch", None)
    if watch and (verdict := watch.may(sup, LIBRARIAN, label, failed)) != "go":
        return False if verdict == "again" else None
    if _in_use(sup, LIBRARIAN):
        return False
    if watch:
        watch.ledger.did(LIBRARIAN, label)
    script = str(launcher.repo_root() / "scripts" / "librarian.sh")
    for step in ("stop", "start"):
        if run(["bash", script, step], capture_output=True, timeout=60, check=False).returncode:
            return False
    if not sup.t.has_session(LIBRARIAN):
        return False
    from hub_teams.supervisor import DOORBELL_TEXT

    for _ in range(RING_TRIES):
        sup.t.sleep(RING_GAP_S)
        if not sup.t.session_type(LIBRARIAN, DOORBELL_TEXT):
            break
    return True


def _turn_since(transcript: Path, since: float) -> bool | None:
    """Did a turn after `since` work? True = yes, False = it failed on the login, None = no reply that tells yet."""
    turn = _last_turn(transcript)
    if turn is None or turn[1] <= since or turn[0] == "api":
        return None
    return turn[0] == ""


def still_here(sup: TeamSupervisor, agent: str, team: str | None) -> bool:
    """False for a record that can never be followed: an agent no longer a member of its team, or a record without the team
    (written before restarts were followed)."""
    if team is None:
        return False
    loaded = sup.reg.load(team) if team else None
    return loaded is None or any(m.agent_id == agent for m in loaded[0].members)


def worked_since(sup: TeamSupervisor, agent: str, team: str, since: float) -> bool | None:
    """Has a turn of this restarted agent worked since? None = no longer expected to (its team or itself was stopped)."""
    if not team:
        transcript = _newest(agent)
    else:
        loaded = sup.reg.load(team)
        if loaded is None or loaded[1] != "running":
            return None
        if agent in sup.reg.memory(team).get("stopped_members", []):
            return None
        spec = loaded[0]
        m = spec.member(agent)
        record = identity.read_record(launcher.member_dir(spec, m))
        sid = str(record.get("session_id") or m.session_id or "")
        transcript = sup._transcript(sid) if sid else None
    return bool(transcript) and _turn_since(transcript, since) is True


def _jarvis(sup: TeamSupervisor, label: str, run: Callable[..., Any]) -> Later | None:
    """None = not this one's business (another account, or it still works: left alone)."""
    if (failed := _stopped(JARVIS, label)) is None:
        return None

    def left(why: str) -> Later:
        return lambda: ([], [JARVIS], SAY_JARVIS_LEFT.format(why=why))

    watch = getattr(sup, "signin_watch", None)
    if watch and (verdict := watch.may(sup, JARVIS, label, failed)) != "go":
        return left("it is still signed out after a restart") if verdict == "again" else None

    # ending its session is safe only while something starts it again
    job = run(["launchctl", "print", f"gui/{os.getuid()}/{JARVIS_SERVICE}"], capture_output=True, text=True, timeout=10, check=False)  # fmt: skip
    if job.returncode or "state = running" not in job.stdout:
        return left("its supervisor is not running")
    if sup.t.has_session(JARVIS) and (why := _in_use(sup, JARVIS)):
        return left(why)
    since = sup.clock()
    if watch:
        watch.ledger.did(JARVIS, label)
    if sup.t.has_session(JARVIS):
        sup.t.kill_session(JARVIS)
    sup.log("signin_restart", member=JARVIS)
    rung = False

    def seen() -> tuple[list[str], list[str], str] | None:
        nonlocal rung
        newest = _newest(JARVIS)
        turn = _turn_since(newest, since) if newest else None
        if turn is True:
            return [JARVIS], [], SAY_JARVIS_BACK
        if turn is False:
            return [], [JARVIS], SAY_JARVIS_OUT
        if sup.clock() - since > JARVIS_WAIT_S:
            return [], [JARVIS], SAY_JARVIS_UNSEEN
        if not rung and sup.t.has_session(JARVIS):  # one line makes it take a turn
            from hub_teams.supervisor import DOORBELL_TEXT

            rung = not sup.t.session_type(JARVIS, DOORBELL_TEXT)
        return None

    return seen
