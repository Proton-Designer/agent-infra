"""team-supervisor: one per host (launchd), looking after every running team on it (docs/80-agent-teams.md §4.7, §5).

Each tick it (1) takes pending provision runs for this host (create/start/stop/pause/resume/edit) and executes them, (2) per running team:
restarts crashed members with backoff, applies the compaction policy, applies the usage policy, and (3) every 30 s reports member state
(idle/busy/compacting/paused/down + ctx %) to the hub. Nothing blocks: compaction is a small state machine advanced one step per tick, so
a slow checkpoint in one team never stalls another. Per-team memory (backoff, cooldowns, pause record, in-flight compaction) lives in the
registry files, so a restarted supervisor continues where it was.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from hub_teams import (
    accounts,
    away,
    blocked,
    budget,
    card_folders,
    charter,
    dialogs,
    guard,
    history,
    host_metrics,
    identity,
    jobs,
    launcher,
    policies,
    refusals,
    say_once,
    screen,
    selfwatch,
    signin_flow,
    signin_restart,
    signin_watch,
    signins,
    small_ones,
    tailnet_key,
)
from hub_teams.api import ApiError, HubApi
from hub_teams.provision import Provisioner
from hub_teams.registry import Registry
from hub_teams.resources import control as resource_control
from hub_teams.resources import refresh, renew
from hub_teams.resources import store as resource_store
from hub_teams.spec import Member, SpecError, TeamSpec, parse_spec, spec_dict_from_hub
from hub_teams.teardown import Teardown
from hub_teams.tmuxio import SHELLS, Tmux
from ops import beats

ADOPTED_CHECKPOINT = (
    "Checkpoint before compaction: write your current task and stage, commits, uncommitted files, exact next step and decisions to "
    "{plan} with the Write tool, then end your turn. Start nothing else."
)
RESUME_GIVE_UP_S = 4 * 3600  # a pane that never became free in this long: said in the log
ADOPTED_OP_MAX_S = 1800  # a checkpoint that could never be followed up (someone kept typing) is dropped, not left to block the others
CHECKPOINT = (
    "Checkpoint: save your work now. Update RESUME_PLAN-{agent}.md (current task and stage, commits, uncommitted files, exact next step, "
    "decisions, assumptions) and your LANE file, commit anything finished, then stop at the next safe boundary and end your turn."
)
PAUSE_TEXT = "Usage pause: " + CHECKPOINT
RESUME_TEXT = "Resume: re-read .agent-team/TEAM.md, your ROLE file and RESUME_PLAN-{agent}.md, then continue from its exact next step. If it says idle, stay idle."
CHARTER_TEXT = "The team charter changed ({what}). Re-read .agent-team/TEAM.md and your ROLE file, and call my_role() for the live hierarchy."
REPORT_EVERY_S = 30.0
# the host's record of a team against the hub's: asked this often, said once when they stay different this long
RECORD_EVERY_S, RECORD_SAY_S = 120.0, 600.0
TEAM_STATES = ("running", "paused", "stopped")
QUEUE_REPORT_S = 600  # JOBS-LEASE: a shorter wait is not reported
CHECKPOINT_WAIT_S = 300.0
COMPACT_WAIT_S = 1200.0
BACKOFF_CAP_S = 300.0
# TASK-234: a fixed line, no content (ADR 0008)
DOORBELL_TEXT = "Check your hub inbox: read_inbox with mentions_only=true first"
OWED_GIVE_UP_S = 24 * 3600
DOORBELL_SETTLE_S = 1.0
CRASHLOOP_N = 4  # more than this many restarts inside 10 minutes = a crash loop
# TASK-204: restore and identity
DEAD_FOR_S = 20.0  # an adopted window must look dead this long (someone may be restarting claude in it by hand)
ABSENT_FOR_S = 120.0  # running with its own mcp.json but not on the hub this long = identity lost
IDLE_FOR_S = 60.0  # relaunch for identity only after this long idle with an empty input box
IDENTITY_MAX_PER_H = (
    2  # then stop trying and say so: a bad token must not restart a member for ever
)
DIALOG_MOVES_S = 900.0
DIALOG_ALERT_S = 120.0  # a member waiting at a dialog this long is said out loud
LOGIN_RELAUNCH_S = 30.0  # a login-expired screen seen this long: relaunched (same session)
LOGIN_AGAIN_S = 1800.0
HEAL_EVERY_S = 600.0
RESUBMIT_MAX_AGE_S = (
    3600.0  # an older failed prompt is shown to its person, never sent again on their behalf
)
RESUBMIT_GIVE_UP_S = 600.0
RESUBMIT_MAX_CHARS = 8000
SHELL_DEAD_S = (
    300.0  # a window with a bare shell is replaced only after this long with an EMPTY command line
)
TRANSCRIPT_FRESH_S = 60.0  # a transcript written this recently: someone is using the session
LOST_ALERT_S = 900.0  # without its identity this long: say so (it may never look idle)
# DISK-HYGIENE: said under Needs you below the first figure, again a day later while it lasts, over only above the second
BUILD_ROOM_GB = (
    15  # what may go in Docker is asked for here, a little before tests and builds are held
)
DISK_LOW = 20 * 2**30
DISK_CLEAR = 25 * 2**30
DISK_WORSE = (10 * 2**30, 5 * 2**30)  # said again at once under each of these
DISK_REPEAT_S = 86400.0
DISK_EVERY_S = 300.0
HOLD_FILE = (
    "NO_RESTORE"  # `<home>/.agent-team/NO_RESTORE`: someone is taking the team down on purpose
)


def disk_free() -> int:
    data = "/System/Volumes/Data"
    return shutil.disk_usage(data if os.path.isdir(data) else "/").free


def _du(path: str) -> int:
    """Bytes under `path` (0 when it cannot be measured). du also prints a total when some entries are unreadable."""
    try:
        done = subprocess.run(["/usr/bin/du", "-skx", path], capture_output=True, text=True, timeout=300, check=False)  # fmt: skip
        return int(done.stdout.split()[0]) * 1024
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return 0


def disk_cause() -> str:
    """One line: how big the places are that builds leave things in, biggest first."""
    try:
        tmp = subprocess.run(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True, timeout=5, check=False).stdout.strip()  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        tmp = ""
    home = Path.home()
    places = {
        "temp files": [tmp] if tmp else [],
        "task worktrees": [str(p) for p in home.glob("dev/*-wt")],
        "container VM disk": [str(home / ".colima")],
    }
    sizes = {name: sum(_du(p) for p in paths) for name, paths in places.items()}
    found = [f"{name} {n / 2**30:.1f} GiB" for name, n in sorted(sizes.items(), key=lambda x: -x[1]) if n]  # fmt: skip
    return "Build leftovers: " + ", ".join(found) if found else "Cause not measured"


def dialog_line(who: str, window: str, kind: str, tool: str, leads: bool) -> str:
    """The one message about a member that waits at a dialog. A question is not a fault: it says so. `leads`: the member is the
    team's lead, so the reader is the person the question was put to."""
    if kind == "question":
        if leads:
            return f"{who} asked you a question and is waiting for your answer in tmux window {window} (or answer in chat)."
        return f"{who} asked a question and is waiting for an answer in tmux window {window}."
    if kind == "permission":
        what = f" ({tool})" if tool else ""
        return f"{who} is stuck at a permission prompt{what} in tmux window {window}. It needs Allow or Deny there."
    return f"{who} has been waiting at a dialog for 2 minutes in tmux window {window}. It needs a keypress there."


def screen_line(who: str, window: str, line: str) -> str:
    return f'Needs you: {who} cannot hear anything, its tmux window {window} shows: "{line}"'


def limit_dm(who: str, window: str, line: str) -> str:
    return f'Needs you: {who} stopped at Claude\'s usage limit (tmux window {window}): "{line}"'


def ring_pane(
    t: Any,
    spec: TeamSpec,
    m: Member,
    box: Callable[[], str],
    login_live: bool | None = None,
    text: str = "",
) -> str:
    """Type the doorbell line into an EMPTY input box, looked at twice. Only the box decides (and busy/dialog on the second
    look): a banner or an animation elsewhere on the screen (Claude Code's startup screen) is not someone typing."""
    why = screen.blocker(box(), login_live)
    if why:
        return f"skipped:{why}"
    time.sleep(DOORBELL_SETTLE_S)
    if screen.blocker(box(), login_live):
        return "skipped:pane_changed"
    live = {} if login_live is None else {"login_live": login_live}
    why = t.type(spec.tmux_session, m.window, text or DOORBELL_TEXT, **live)
    return f"skipped:{why}" if why else "rung"


# RM-6: sleeping members. Waking works also while the manager is paused; only putting to sleep stops then
WAKE_AT_ONCE = 2  # windows opened side by side
WAKE_POLL_S = 2.0  # how often the hub is asked about sleepers, while there are any
WAKE_IDLE_POLL_S = 30.0  # with none known here: only to put right what a lost report left
WAKE_RETRY_S = 300.0  # after the second failed start
NOT_STARTED_S = 60.0  # "not now" (the Claude config is busy) is a failed start only once it has lasted this long
# a command asks only that the conversation is not moving right now; an hour of stillness is the automatic rule's, not a command's
COMMAND_QUIET_S = 120.0
RESTART_HELD_TELL_S = (
    7200.0  # an asked restart that has waited this long is told to the team's lead, once
)
RING_OWED_S = (
    600.0  # after this an opened member's ring is left to the hub's own rings and the unread alarm
)


# phase 4: the sign of life the keeper reads (ops/beats.py), one part a loop (ops/keeper_table.py says how long each may be silent)
SERVICE = "team-supervisor"
PARTS = ["main", "members", "machine", "disk", "memory", "guard", "jobs"]


SERVER_NOTE, REPAIR_SWITCH = "tmux-server.json", "tmux-repair.on"  # F9, in the state folder
SOCKET_SAY_S = 5.0  # a lost socket file is said once it has been gone this long
SOCKET_SAY_ON_S = 60.0  # with the repair switched on: only if it did not help within this
SOCKET_ASK_S = 30.0  # with the repair switched on: the server is asked again this often

# A hub that says no (ApiError) or is not there at all (the rest). A step that only tells the hub catches these, so that what the
# host does by itself goes on: watching, starting a crashed member again, the signs of life
HUB_AWAY = (ApiError, httpx.TransportError, ConnectionError, TimeoutError)


def hub_away(e: BaseException) -> bool:
    """A hub that is not there, or says no, is not this program's fault: its loop still did its pass."""
    return isinstance(e, HUB_AWAY)


def _record(file: Path) -> dict[str, Any]:
    """What a say_once file holds; {} when it is absent or damaged."""
    try:
        kept = json.loads(file.read_text())
    except (OSError, ValueError):
        return {}
    return kept if isinstance(kept, dict) else {}


def _keep(file: Path, had: dict[str, Any], record: dict[str, Any]) -> None:
    if record != had:
        file.write_text(json.dumps(record))


class TeamSupervisor:
    def __init__(
        self,
        host: str,
        api: HubApi,
        registry: Registry,
        team_launcher: launcher.TeamLauncher,
        provisioner: Provisioner,
        tmux: Tmux,
        usage_file: Path,
        projects_dir: Path | None = None,
        roots: tuple[Path, ...] | None = None,
        clock: Callable[[], float] = time.time,
        log: Callable[[str, dict[str, Any]], None] | None = None,
        procs: Callable[[], list[identity.Proc]] = identity.read_procs,
    ):
        self.host, self.api, self.reg, self.launcher, self.prov, self.t = (
            host,
            api,
            registry,
            team_launcher,
            provisioner,
            tmux,
        )
        self.usage_file, self.projects_dir, self.roots, self.clock = (
            usage_file,
            projects_dir,
            roots,
            clock,
        )
        self._log = log
        self._poll_error = ""
        self.teardown = Teardown(
            api,
            provisioner.store,
            team_launcher,
            registry,
            roots,
            stop=self._stop_for_teardown,
            log=lambda s: self.log("teardown", msg=s),
        )
        self._last_report: dict[str, float] = {}
        self._small_ones_asked = float("-inf")
        self._healed: dict[tuple[str, str], float] = {}  # (team, member) -> last wake repair
        self._record_asked: dict[
            str, float
        ] = {}  # team -> when the hub was last asked for its status
        self._record_differs: dict[str, tuple[float, bool]] = {}  # team -> (different since, said)
        self._lost_now: dict[
            str, int
        ] = {}  # tmux servers whose socket file is gone, as last looked
        self._socket_lost: dict[
            str, dict[str, Any]
        ] = {}  # per tmux server: the lost socket being dealt with
        self._ring_results: dict[
            str, dict[str, str]
        ] = {}  # DELIVERY-LOOP C: team -> {member: rung | skipped:<why> | no_pane}, reported next
        self._folder_orders: dict[str, tuple[Path, dict[str, Any]]] = {}  # item 44
        self._doorbells: dict[str, set[str]] = {}  # TASK-234: team -> members the hub asks to ring
        self._renew_at: dict[str, float] = {}  # RM-3: team -> when its members were last looked at
        self._renew_said: dict[str, str] = {}  # agent -> what held it, logged when that changes
        self._brain_said: dict[
            str, set[str]
        ] = {}  # team -> members the hub says may read the Brain
        self._asked_sleepers = 0.0  # RM-6: when the hub was last asked about sleepers
        self._compact_at: dict[
            str, dict[str, int]
        ] = {}  # COMPACT-ENFORCE: team -> member -> threshold, from the hub
        self._net_written: dict[
            str, dict[str, int]
        ] = {}  # ... the thresholds the launch files were last written with
        self.procs = procs
        self.reaper = guard.Reaper(log=self.log, state=registry.base / "guard_groups.json")
        self.budget = budget.Budget()
        self.loadwatch = budget.LoadWatch()
        self.alert: dict[str, Any] | None = None
        self.mem_watch = selfwatch.SelfWatch()
        self.account_names: dict[
            str, str
        ] = {}  # label -> Ayman's name for it, as the hub last said
        self.signin_watch = signin_watch.Watch(registry.base, clock)
        self.signin = signin_flow.Flow(
            host,
            api,
            registry.base,
            claude=lambda: getattr(self.launcher, "claude", "claude"),
            names=lambda: self.account_names,
            log=self.log,
            renewed=self.signin_watch.ledger.noted,
        )
        self._refusal_route = False  # item 41: look for refusals at all? the hub's last answer says
        self._live: dict[
            str, dict[str, bool]
        ] = {}  # team -> agent id -> on the hub (last report's answer)
        self._ident: dict[
            str, dict[str, str]
        ] = {}  # team -> agent id -> ok|lost (the heartbeat reads it)
        self._events: dict[
            str, set[str]
        ] = {}  # team -> members relaunched for identity, not yet told to the hub
        self._dialog_mark: dict[str, str] = {}  # agent -> the dialog its window showed last
        self._since: dict[
            tuple[str, str, str], float
        ] = {}  # (kind, team, agent) -> when first seen so
        self._refreshed: set[str] = (
            set()
        )  # adopted teams whose member files this process has rewritten
        self._hooks_fresh: set[str] = (
            set()
        )  # teams whose repository's git hooks were looked at since this start
        self._bin_fresh: set[str] = (
            set()
        )  # teams whose .agent-team/bin this process has brought up to date

    def _stop_for_teardown(self, spec: TeamSpec) -> None:
        if self.reg.status(spec.slug) is not None:
            self.stop_team(
                spec
            )  # checkpoints busy members first (RESUME_PLANs are what the archive keeps)
            self.reg.set_status(spec.slug, "archived")
        else:
            self.launcher.stop(
                spec
            )  # a repeat run with no registry entry: just make sure nothing is running

    def log(self, event: str, **kw: Any) -> None:
        if self._log:
            self._log(event, kw)

    # ------------------------------------------------------------------ member facts
    def _pane(self, spec: TeamSpec, m: Member) -> str:
        return self.t.pane(spec.tmux_session, m.window, 40)

    def _box(self, spec: TeamSpec, m: Member) -> str:
        """The pane as a person sees what is TYPED: Claude Code draws a placeholder ("Try ...") or a suggestion faint in an EMPTY
        input box, so the plain capture always looks typed-in. Faint runs are removed (identity.without_dim); real typing stays."""
        styled = self.t.pane_styled(spec.tmux_session, m.window, 40)
        return identity.without_dim(styled) if styled else self._pane(spec, m)

    def _pct(self, m: Member, pane: str = "", spec: TeamSpec | None = None) -> float | None:
        """Context % of a member: the status line's own `ctx NN%` first, else the transcript over the model's real window, else None
        (unknown). Unknown is reported as unknown and NEVER triggers a compaction (TASK-175). An adopted member's session id is not
        known, so its status line is the only source."""
        s = policies.statusline_pct(pane)
        if s is not None:
            return s
        if spec is not None and spec.observed(m):
            return None
        tr = launcher.transcript_for(m.session_id, self.projects_dir)
        return policies.context_pct(tr) if tr else None

    def _transcript(self, sid: str) -> Path | None:
        return launcher.transcript_for(sid, self.projects_dir)

    def _proc(self, spec: TeamSpec, m: Member, procs: list[identity.Proc]) -> identity.Proc | None:
        pid_of = getattr(self.t, "pane_pid", None)
        if pid_of is None or not procs:
            return None
        if not self.t.has_session(spec.tmux_session) or m.window not in self.t.windows(
            spec.tmux_session
        ):
            return None
        return identity.claude_under(procs, pid_of(spec.tmux_session, m.window))

    def _dead(self, spec: TeamSpec, m: Member, procs: list[identity.Proc]) -> bool:
        """An adopted member is dead only when nothing says otherwise: no window, or a bare shell with no status line, no claude under
        it and no other child process (someone's ssh or editor in that pane is left alone)."""
        if self._proc(spec, m, procs) is not None or self._adopted_alive(spec, m):
            return False
        s = spec.tmux_session
        if not self.t.has_session(s) or m.window not in self.t.windows(s):
            return True
        pid_of = getattr(self.t, "pane_pid", None)
        pid = pid_of(s, m.window) if pid_of else None
        return pid is None or not identity.has_children(procs, pid)

    def _adopted_alive(self, spec: TeamSpec, m: Member) -> bool:
        """An adopted window is up when it exists AND either its foreground process is not a bare shell or its pane shows Claude's status
        line. The build team's lead runs claude under a restart script (foreground `bash`), which the managed check would call down."""
        s = spec.tmux_session
        if not self.t.has_session(s) or m.window not in self.t.windows(s):
            return False
        if self.t.pane_command(s, m.window) not in SHELLS:
            return True
        return policies.statusline_pct(self._pane(spec, m)) is not None

    def observe(self, spec: TeamSpec, status: str, now: float) -> None:
        """OBSERVE ONLY (adopted teams, TASK-173): report presence, busy/idle and ctx % to the hub. No restarts, no compaction, no usage
        pause, no typing into any window here: the overnight-session scripts own those for the team's own members (`pause_hosted`
        covers the members added from the console)."""
        facts: list[dict[str, Any]] = []
        held = self._hosted_paused(spec)
        for m in spec.members:
            if not self._adopted_alive(spec, m):
                facts.append(
                    {"agent_id": m.agent_id, "state": "down", "ctx_pct": None, "at": _iso(now)}
                )
                continue
            pane = self._pane(spec, m)
            state = (
                "compacting"
                if policies.pane_compacting(pane)
                else ("busy" if policies.pane_busy(pane) else "idle")
            )
            facts.append(
                {
                    "agent_id": m.agent_id,
                    "state": "paused" if m.agent_id in held else state,
                    "ctx_pct": self._pct(m, pane, spec),
                    "at": _iso(now),
                }
            )
        self._report(spec, now, status, facts)

    # ------------------------------------------------------------------ TASK-204: restore and identity (the main loop only)
    def _held(self, spec: TeamSpec) -> bool:
        return (spec.team_dir / HOLD_FILE).exists()

    def _for(self, kind: str, spec: TeamSpec, m: Member, cond: bool, now: float) -> float:
        """How long `cond` has held for this member (0 when it does not)."""
        key = (kind, spec.slug, m.agent_id)
        if not cond:
            self._since.pop(key, None)
            return 0.0
        return now - self._since.setdefault(key, now)

    def restore_adopted(self, spec: TeamSpec, now: float) -> None:
        """Bring back every adopted member whose window is missing or dead: same session, same identity. Live members are not touched."""
        if spec.slug not in self._refreshed and spec.team_dir.is_dir():
            # once per supervisor start: the member files (also used by hand and by start-team.sh) match this code
            launcher.install_bin(spec)
            for m in spec.members:
                self.launcher.write_files(spec, m)
            self._refreshed.add(spec.slug)
        if self._held(spec):
            return
        mem = self.reg.memory(spec.slug)
        procs = self.procs()
        if not procs:
            return  # `ps` failed: know nothing, start nothing
        for m in spec.members:
            dead = self._dead(spec, m, procs)
            window = dead and self.t.has_session(spec.tmux_session)
            window = window and m.window in self.t.windows(spec.tmux_session)
            need = DEAD_FOR_S
            if window:  # a shell someone may be using: only an empty command line, and only after 5 minutes of it
                need, dead = SHELL_DEAD_S, identity.shell_line_is_empty(self._styled(spec, m))
            if self._for("dead", spec, m, dead, now) < need or not dead:
                continue
            sid = identity.restorable_session(
                launcher.member_dir(spec, m), m.session_id, self._transcript
            )
            # one the host runs that never came up has nothing to resume: it is started fresh
            sid = sid or (m.session_id if m.managed else None)
            why = (
                self._session_in_use(spec, m, sid, procs)
                if sid
                else "no recorded session with a transcript to resume"
            )
            if why or not sid:
                if self._once(mem, "no_restore", m, why):
                    self.log("restore_skipped", team=spec.slug, member=m.agent_id, reason=why)
                continue
            mem.get("no_restore", {}).pop(m.agent_id, None)
            self._restart(spec, m, mem, now, sid)
            procs = self.procs()
            if not procs:
                break  # `ps` failed: the others are not known to be down
        self.reg.save_memory(spec.slug, mem)

    @staticmethod
    def _once(mem: dict[str, Any], key: str, m: Member, value: str) -> bool:
        seen = mem.setdefault(key, {})
        if seen.get(m.agent_id) == value:
            return False
        seen[m.agent_id] = value
        return True

    def _styled(self, spec: TeamSpec, m: Member) -> str:
        styled = getattr(self.t, "pane_styled", None)
        return styled(spec.tmux_session, m.window) if styled else self._pane(spec, m)

    def _session_in_use(
        self,
        spec: TeamSpec,
        m: Member,
        sid: str,
        procs: list[identity.Proc],
        own_pid: int | None = None,
        transcript_too: bool = True,
    ) -> str:
        """Why this session must not be resumed now ("" = it is free): resuming a live conversation twice corrupts it. `own_pid` is the
        process about to be replaced."""
        if not procs:  # `ps` failed: "not seen" would read as free
            return "could not check whether its session is running elsewhere on this host"
        if identity.running_elsewhere([p for p in procs if p.pid != own_pid], sid):
            return "its session is already running elsewhere on this host"
        for (
            slug
        ) in self.reg.slugs():  # a claude that took it with /resume shows no id on its command line
            loaded = self.reg.load(slug)
            if loaded is None:
                continue
            for other in loaded[0].members:
                if (slug, other.agent_id) == (spec.slug, m.agent_id):
                    continue
                proc = self._proc(loaded[0], other, procs)
                rec = identity.read_record(launcher.member_dir(loaded[0], other))
                if proc is not None and proc.pid != own_pid and rec.get("session_id") == sid:
                    return f"its session is live in {other.agent_id}'s pane"
        tr = self._transcript(sid) if transcript_too else None
        try:
            if tr is not None and time.time() - tr.stat().st_mtime < TRANSCRIPT_FRESH_S:
                return "its transcript was written in the last minute"
        except OSError:
            pass
        return ""

    def check_lost(
        self, spec: TeamSpec, m: Member, mem: dict[str, Any], lost: bool, now: float
    ) -> None:
        """Without its identity for 15 minutes (never idle, held, or given up): one message to the lead (Ayman for the lead)."""
        told = mem.setdefault("lost_alert", {})
        held = self._for("lost", spec, m, lost, now)
        if not lost:
            told.pop(m.agent_id, None)
            return
        if held < LOST_ALERT_S or told.get(m.agent_id):
            return
        to = spec.lead.agent_id if m.agent_id != spec.lead.agent_id else "ayman"
        try:
            self.api.send_dm(
                to,
                f"{m.agent_id} ({m.role_title}) has been running without its hub identity for 15 minutes and has not been "
                f"relaunched. It is in tmux window {spec.tmux_session}:{m.window}.",
                {"kind": "team_identity_lost", "team_id": spec.slug, "agent_id": m.agent_id},
            )
        except HUB_AWAY as e:
            self.log("lost_alert_failed", team=spec.slug, member=m.agent_id, error=str(e))
            return
        told[m.agent_id] = True
        self.log("identity_lost_alert", team=spec.slug, member=m.agent_id)

    def relaunch_logged_out(
        self, spec: TeamSpec, m: Member, mem: dict[str, Any], now: float
    ) -> None:
        """A member at a login-expired screen is relaunched with the SAME session (launch.sh resumes it), which picks up the
        current login. Never an adopted member's window, and at most once in LOGIN_AGAIN_S: a login nobody has is not looped on."""
        last = mem.setdefault("login_relaunch", {})
        if (
            spec.observed(m)
            or mem.get("paused")
            or m.agent_id in mem.get("stopped_members", [])
            or m.agent_id in mem.get("asleep", {})
            or now - float(last.get(m.agent_id, 0)) < LOGIN_AGAIN_S
        ):
            return
        sid = identity.read_record(self.launcher_dir(spec, m)).get("session_id") or m.session_id
        last[m.agent_id] = now
        self._remember_failed(spec, m, mem, str(sid or ""), now)
        self.reg.save_memory(spec.slug, mem)
        if self.launcher.start_member(spec, replace(m, session_id=str(sid))):
            self.launcher.settle_member(spec, m)
            self.log("login_relaunch", team=spec.slug, member=m.agent_id)

    def _remember_failed(
        self, spec: TeamSpec, m: Member, mem: dict[str, Any], sid: str, now: float
    ) -> None:
        """Before a login relaunch (the input box is lost with it): note WHICH of the person's prompts failed, once per prompt.
        Only its id is kept; the words stay in the transcript. An old one is not sent again, it is said."""
        found = identity.failed_prompt(self._transcript(sid) if sid else None)
        if not found or found[1].strip() == DOORBELL_TEXT:  # our own line: the ring covers it
            return
        _uid, text, at = found
        # by session and WORDS: a re-typed prompt that fails again is a new turn with a new id, and must not go round for ever
        key = hashlib.sha256(f"{sid}\0{text.strip()}".encode()).hexdigest()
        sent, said = mem.setdefault("resubmitted", []), mem.setdefault("resubmit_said", [])
        if key in said:
            return
        if key in sent:
            why = "was sent again once and failed again"
        elif now - at <= RESUBMIT_MAX_AGE_S and len(text) <= RESUBMIT_MAX_CHARS:
            mem.setdefault("resubmit", {})[m.agent_id] = {
                "uuid": _uid,
                "key": key,
                "sid": sid,
                "since": now,
            }
            return
        else:
            why = "was not sent again (too old to repeat without you)"
        to = spec.lead.agent_id if m.agent_id != spec.lead.agent_id else "ayman"
        try:
            self.api.send_dm(
                to,
                f"Needs you: a prompt typed to {m.agent_id} {_span(now - at)} ago failed on an expired login. It {why}. It is in that "
                "session's history: type it again if you still want it.",
                {"kind": "team_prompt_not_resent", "team_id": spec.slug, "agent_id": m.agent_id},
            )
        except HUB_AWAY as e:
            self.log("resubmit_notice_failed", team=spec.slug, member=m.agent_id, error=str(e))
            return
        said.append(key)

    def resubmit(self, spec: TeamSpec, m: Member, mem: dict[str, Any], now: float) -> None:
        """After the relaunch: type the person's failed prompt once, through the same guard as every ring."""
        want = mem.get("resubmit", {}).get(m.agent_id)
        if not want:
            return
        found = identity.failed_prompt(self._transcript(want["sid"]))
        if not found or found[0] != want["uuid"] or now - want["since"] > RESUBMIT_GIVE_UP_S:
            del mem["resubmit"][m.agent_id]  # answered or replaced meanwhile, or never ready
            self.reg.save_memory(spec.slug, mem)
            return
        if not self.launcher.member_alive(spec, m):
            return
        text = "".join(c for c in found[1] if c == "\n" or c.isprintable())
        live = self._login_live(spec, m)
        result = ring_pane(self.t, spec, m, lambda: self._box(spec, m), live, text)
        if result != "rung":
            return
        del mem["resubmit"][m.agent_id]
        mem.setdefault("resubmitted", []).append(want["key"])
        self.reg.save_memory(spec.slug, mem)
        self.log("prompt_resubmitted", team=spec.slug, member=m.agent_id)

    def _session_since(self, spec: TeamSpec, m: Member) -> tuple[Path | None, float]:
        """The member's transcript and when its session last started."""
        rec = identity.read_record(self.launcher_dir(spec, m))
        sid = str(rec.get("session_id") or m.session_id or "")
        return self._transcript(sid) if sid else None, float(rec.get("at") or 0)

    def _login_live(self, spec: TeamSpec, m: Member) -> bool | None:
        return identity.login_live(*self._session_since(spec, m))

    @staticmethod
    def launcher_dir(spec: TeamSpec, m: Member) -> Path:
        return launcher.member_dir(spec, m)

    def heal_wakes(self, spec: TeamSpec, wanted: list[Any], now: float) -> None:
        """TEAM-WAKE-FROM-START: the hub named members with no wake registered: register each running one from here (its own
        hook, its own token; nothing typed, nothing restarted). Tried again after HEAL_EVERY_S while the hub still names it."""
        for m in spec.members:
            key = (spec.slug, m.agent_id)
            if m.agent_id not in wanted or now - self._healed.get(key, 0) < HEAL_EVERY_S:
                continue
            alive = (
                self._adopted_alive(spec, m)
                if spec.observed(m)
                else self.launcher.member_alive(spec, m)
            )
            if not alive:
                continue
            self._healed[key] = now
            sid = identity.read_record(self.launcher_dir(spec, m)).get("session_id") or m.session_id
            ok = self.launcher.register_wake(spec, m, str(sid or ""))
            self.log(
                "wake_registered" if ok else "wake_register_failed",
                team=spec.slug,
                member=m.agent_id,
            )

    def _this_dialog(
        self, spec: TeamSpec, m: Member, mark: str, kind: str, held: float, had: Any, now: float
    ) -> tuple[str, float, dict[str, Any]]:
        """(which dialog it is, how long it has stood there, the records of this lead's dialogs). Another dialog is another subject
        with 2 minutes of its own. One whose text never stands still goes by its kind alone, after 15 minutes."""
        kinds = dict(had) if isinstance(had, dict) else {}
        if had is True:  # told by a supervisor that kept no record
            kinds[mark] = say_once.told(now)
        for k in [
            k for k in kinds if k != mark
        ]:  # not on the screen: over, and forgotten when its 6 hours are
            kinds[k] = say_once.good(kinds[k], now, clear=False).record
            if now - kinds[k].get("at", 0.0) >= say_once.QUIET_S:
                del kinds[k]
        if self._dialog_mark.get(m.agent_id) != mark:
            self._dialog_mark[m.agent_id] = mark
            self._for("dialog_text", spec, m, False, now)
        stood = self._for("dialog_text", spec, m, True, now)
        told_in_it = any(r.get("at", 0.0) > now - held for r in kinds.values())
        if stood < DIALOG_ALERT_S and held >= DIALOG_MOVES_S and not told_in_it:
            return kind, held, kinds
        return mark, min(stood, held), kinds

    def check_dialogs(self, spec: TeamSpec, now: float) -> None:
        """A member never sits at a dialog unnoticed: after 2 minutes its lead gets one message per dialog, and Ayman for the lead one
        per dialog by the rule of say_once: another question is told after its own 2 minutes, the same one that comes and goes is not
        said again. Nothing is typed."""
        mem = self.reg.memory(spec.slug)
        told = mem.setdefault("dialog_alert", {})
        for m in spec.members:
            up = self.t.has_session(spec.tmux_session) and m.window in self.t.windows(
                spec.tmux_session
            )
            pane = self._pane(spec, m) if up else ""
            if up:
                self.resubmit(spec, m, mem, now)
            screen, line = dialogs.blocked_screen(pane) if up else ("", "")
            live = self._login_live(spec, m) if up else None
            if screen == "login" and live is False:
                screen = line = ""  # replayed history above a healthy prompt
            elif (
                live and not screen
            ):  # the error has notices under it, or scrolled: the transcript still says so
                screen, line = "login", "Login expired · Please run /login (from its transcript)"
            if up and not screen and (said := identity.limit_stop(*self._session_since(spec, m))):
                screen, line = "limit", said
            waiting = up and (dialogs.showing_dialog(pane) or bool(screen))
            held = self._for("dialog", spec, m, waiting, now)
            leads = m.agent_id == spec.lead.agent_id
            had = told.get(m.agent_id)
            if not waiting:
                self._dialog_mark.pop(m.agent_id, None)
                if leads and isinstance(had, dict):
                    told[m.agent_id] = {
                        k: say_once.good(r, now, clear=False).record for k, r in had.items()
                    }
                else:
                    told.pop(m.agent_id, None)
                continue
            if screen == "login" and live and held >= LOGIN_RELAUNCH_S:  # proven, never a guess
                if not policies.pane_busy(pane):  # never a member at work
                    self.relaunch_logged_out(spec, m, mem, now)
            kind, tool = dialogs.dialog_kind(pane)
            if screen:
                kind = f"{screen}_screen"
            kinds: dict[str, Any] = {}
            if leads:
                mark = kind if screen else f"{kind}:{dialogs.fingerprint(pane)}"
                mark, held, kinds = self._this_dialog(spec, m, mark, kind, held, had, now)
                told[m.agent_id] = kinds
            if held < DIALOG_ALERT_S or (had and not leads):
                continue
            said = say_once.bad(kinds.get(mark), now) if leads else None
            if said and not said.tell:
                kinds[mark] = said.record
                continue
            to = "ayman" if leads else spec.lead.agent_id
            try:
                self.api.send_dm(
                    to,
                    (limit_dm if screen == "limit" else screen_line)(
                        m.agent_id, f"{spec.tmux_session}:{m.window}", line
                    )
                    if screen
                    else dialog_line(
                        f"{m.agent_id} ({m.role_title})",
                        f"{spec.tmux_session}:{m.window}",
                        kind,
                        tool,
                        leads,
                    ),
                    {
                        "kind": "team_member_dialog",
                        "team_id": spec.slug,
                        "agent_id": m.agent_id,
                        "dialog": kind,
                    },
                )
            except HUB_AWAY as e:
                self.log("dialog_alert_failed", team=spec.slug, member=m.agent_id, error=str(e))
                continue  # tried again next tick
            told[m.agent_id] = kinds | {mark: said.record} if said else True
            self.log("member_dialog", team=spec.slug, member=m.agent_id)
        self.reg.save_memory(spec.slug, mem)

    def check_identity(self, spec: TeamSpec, status: str, now: float) -> None:
        """A running member must be its team agent: its own mcp.json on the command line and, after 2 minutes, on the hub. One that is
        not is relaunched at its next idle moment (never mid-turn, never over typed input), at most twice an hour."""
        procs = self.procs()
        mem = self.reg.memory(spec.slug)
        states = self._ident.setdefault(spec.slug, {})
        live = self._live.get(spec.slug) or {}
        for m in spec.members:
            proc = self._proc(spec, m, procs)
            if proc is None:
                states.pop(m.agent_id, None)  # down or unknown: nothing to judge
                self.check_lost(spec, m, mem, False, now)
                self._for("idle", spec, m, False, now)
                continue
            md = launcher.member_dir(spec, m)
            identity.learn_session(md, proc, now)
            named = identity.has_identity(proc.command, md / "mcp.json")
            # absent from the hub counts only when a teammate IS there: otherwise it is the hub or the network, not this member
            absent = (
                named
                and proc.age_s >= ABSENT_FOR_S
                and live.get(m.agent_id) is False
                and any(v for a, v in live.items() if a != m.agent_id)
            )
            absent_s = self._for("absent", spec, m, absent, now)
            lost = not named or (absent and absent_s >= ABSENT_FOR_S)
            states[m.agent_id] = "lost" if lost else "ok"
            self.check_lost(spec, m, mem, lost, now)
            pane = self._pane(spec, m)
            idle = (
                lost
                and not policies.pane_busy(pane)
                and not policies.pane_compacting(pane)
                and identity.input_is_empty(self._styled(spec, m))
            )
            if self._for("idle", spec, m, idle, now) < IDLE_FOR_S or not idle:
                continue
            if status != "running" or self._held(spec) or m.agent_id in mem.get("ops", {}):
                continue
            times = [
                t for t in mem.setdefault("identity", {}).get(m.agent_id, []) if now - t < 3600
            ]
            sid = identity.restorable_session(
                md, identity.session_of(proc.command) or m.session_id, self._transcript
            )
            why = ""
            if not sid:
                why = "no session to resume"
            elif len(times) >= IDENTITY_MAX_PER_H:
                why = "relaunched twice in an hour"
            elif not self.launcher.token_available(spec, m):
                why = "no hub token found for it: a relaunch would only take it down"
            else:
                why = self._session_in_use(spec, m, sid, procs, own_pid=proc.pid)
            if why:
                if self._once(mem, "identity_gave_up", m, why):
                    self.log("identity_gave_up", team=spec.slug, member=m.agent_id, reason=why)
                continue
            mem["identity"][m.agent_id] = [*times, now]
            mem.get("identity_gave_up", {}).pop(m.agent_id, None)
            self.reg.save_memory(spec.slug, mem)  # counted before it is done: a crash must not loop
            if spec.observed(m):
                ok = self.launcher.restore_member(spec, m, sid)
            else:
                ok = self.launcher.start_member(spec, replace(m, session_id=sid))
            ok = ok and self.launcher.settle_member(spec, m)
            for kind in ("idle", "absent"):
                self._since.pop((kind, spec.slug, m.agent_id), None)
            if ok:
                self._events.setdefault(spec.slug, set()).add(m.agent_id)
                self._last_report.pop(spec.slug, None)
            self.log("identity_relaunch", team=spec.slug, member=m.agent_id, ok=ok)
        self.reg.save_memory(spec.slug, mem)

    def _idle(self, spec: TeamSpec, m: Member, checks: int = 2, gap: float = 0.0) -> bool:
        for _ in range(checks):
            if policies.pane_busy(self._pane(spec, m)):
                return False
            if gap:
                time.sleep(gap)
        return True

    def ring_doorbells(self, spec: TeamSpec, status: str, mem: dict[str, Any]) -> None:
        """TASK-234 rung 3, closed loop (DELIVERY-LOOP): type the fixed doorbell line into a member's pane, ANY member, the lead
        included: only into an EMPTY input box that is plainly waiting (a person's typed line, a dialog or permission prompt, a turn
        in progress or a compaction all refuse). What happened to each request is REPORTED to the hub with the next state report
        (`rung`, `skipped:<reason>` or `no_pane`): the hub retries a skip with backoff and never lets the message close silently."""
        if self.unseen(spec):
            return  # kept, and rung when its server can be seen again
        wanted = self._doorbells.pop(spec.slug, set())
        results = self._ring_results.setdefault(spec.slug, {})
        for m in spec.members:
            if m.agent_id not in wanted:
                continue
            if status != "running":
                results[m.agent_id] = "skipped:paused"
            elif mem.get("ops", {}).get(m.agent_id):
                results[m.agent_id] = "skipped:compacting"
            elif m.agent_id in mem.get("asleep", {}):
                results[m.agent_id] = "skipped:asleep"
            elif not self.launcher.member_alive(spec, m):
                results[m.agent_id] = "no_pane"
            else:
                results[m.agent_id] = self._ring_one(spec, m)
            self.log(
                "doorbell" if results[m.agent_id] == "rung" else "doorbell_skipped",
                team=spec.slug,
                member=m.agent_id,
                result=results[m.agent_id],
            )

    def _ring_one(self, spec: TeamSpec, m: Member) -> str:
        return ring_pane(self.t, spec, m, lambda: self._box(spec, m), self._login_live(spec, m))

    @staticmethod
    def _ring_blocker(pane: str) -> str:
        """Why typing into this pane is not safe now, "" when it is."""
        return screen.blocker(pane)

    @staticmethod
    def _owed(spec: TeamSpec, m: Member) -> Path:
        return spec.team_dir / f"OWED-{m.agent_id}.txt"

    def _try(self, spec: TeamSpec, m: Member, text: str, *, busy_ok: bool = False) -> str:
        """Type into a member's pane if it is free (typeonce decides). "" when it went, else why not. What went replaces
        anything still owed to that member. `busy_ok` (a pause, stop or resume line, which must reach a member mid-turn; Claude
        queues it): the box must still be empty, with no dialog and nobody at the keys."""
        busy = {"allow_busy": True} if busy_ok else {}
        line = text.replace("{agent}", m.agent_id)
        why = self.t.type(spec.tmux_session, m.window, line, **busy)
        if not why:
            self._owed(spec, m).unlink(missing_ok=True)
        return why or ""

    def _tell(self, spec: TeamSpec, m: Member, text: str, *, busy_ok: bool = False) -> None:
        """`_try`, and a line that could not go now is kept and typed on a later tick (the newest one wins)."""
        if why := self._try(spec, m, text, busy_ok=busy_ok):
            if spec.team_dir.is_dir():
                self._owed(spec, m).write_text(text)
            self.log("type_deferred", team=spec.slug, member=m.agent_id, why=why)

    def _retry_owed(self, spec: TeamSpec) -> None:
        for m in spec.members:
            owed = self._owed(spec, m)
            if not owed.is_file():
                continue
            if time.time() - owed.stat().st_mtime > OWED_GIVE_UP_S:
                owed.unlink(missing_ok=True)
                self.log("type_given_up", team=spec.slug, member=m.agent_id)
            else:
                self._try(spec, m, owed.read_text())

    def _ask_then_wait(self, spec: TeamSpec, members: list[Member], seconds: float = 45) -> None:
        """Ask each to checkpoint as soon as its box is free, and give it until `seconds` are up to reach a boundary."""
        waiting = list(members)
        asked: set[str] = set()
        end = self.clock() + seconds
        for _ in range(int(seconds / 1.5) + 1):  # bounded even if the clock does not move
            for m in waiting:
                if m.agent_id not in asked and not self._try(spec, m, CHECKPOINT, busy_ok=True):
                    asked.add(m.agent_id)
            if self.clock() >= end:
                return
            time.sleep(1.5)
            waiting = [m for m in waiting if m.agent_id not in asked or not self._idle(spec, m, 1)]
            if not waiting:
                return

    # ------------------------------------------------------------------ provision runs (intents from the hub)
    def await_runs(
        self,
        seconds: float,
        poll: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """The pause between two ticks, spent looking for the owner's Start/Stop/Pause/Resume every `poll` seconds, so a click
        does not wait for the next tick."""
        until = clock() + seconds
        while True:
            self._lost_now = self.socket_gone()
            self._between_ticks()
            left = until - clock()
            if left <= 0:
                return
            sleep(min(max(poll, 0.2), left))

    def unseen(self, spec: TeamSpec) -> bool:
        """The team's tmux server has lost its socket file: nothing of it is looked at, rung, woken or restarted."""
        return self.server_of(spec.tmux_session) in getattr(self, "_lost_now", {})

    def _between_ticks(self) -> None:
        try:
            if not getattr(self, "_lost_now", {}):  # a run taken up now could start a second server
                self.handle_runs()
        except Exception as e:  # noqa: BLE001  the supervisor itself never dies
            self.log("tick_error", error=f"{type(e).__name__}: {str(e)[:120]}")
        self.handle_doorbells()
        try:
            self.handle_card_folders()
        except Exception as e:  # noqa: BLE001  the supervisor itself never dies
            self.log("card_folder_error", error=f"{type(e).__name__}: {str(e)[:120]}")
        try:
            self.wake_sleepers()
        except Exception as e:  # noqa: BLE001
            self.log("wake_error", error=f"{type(e).__name__}: {str(e)[:120]}")
        if flow := getattr(self, "signin", None):
            flow.run_restarts(lambda label: signin_restart.restart(self, label))
            try:
                self.signin_watch.step(self)
            except Exception as e:  # noqa: BLE001  the supervisor itself never dies
                self.log("signin_watch_failed", error=type(e).__name__)

    def handle_card_folders(self) -> None:
        """Item 44: the hub's folder orders, carried out with git and reported card by card."""
        while self._folder_orders:
            slug, (home, orders) = self._folder_orders.popitem()
            for card, seen in card_folders.carry_out(home, orders):
                if error := seen.get("error"):
                    self.log("card_folder_failed", team=slug, card=card, error=error[:120])
                self.api.card_folder(slug, card, self.host, seen)

    def handle_doorbells(self) -> None:
        """WAKE-IDLE-FAST: the hub's doorbell requests are fetched every second like the runs, not with the 30 s state report, so a
        message to an idle member is typed into its pane within seconds. The same safe ring as always (empty, waiting input box only);
        its outcome goes to the hub with the next state report."""
        ask = getattr(getattr(self, "api", None), "doorbells", None)
        if ask is None:
            return
        try:
            wanted = {str(a) for a in ask(self.host)}
        except Exception:  # noqa: BLE001  a missed poll is made up by the state report's own list
            return
        if not wanted:
            return
        for slug in self.reg.slugs():
            loaded = self.reg.load(slug)
            if loaded is None:
                continue
            spec, status = loaded
            mine = {m.agent_id for m in spec.members} & wanted
            if not mine:
                continue
            self._doorbells.setdefault(slug, set()).update(mine)
            try:
                self.ring_doorbells(spec, status, self.reg.memory(slug))
            except Exception as e:  # noqa: BLE001
                self.log("doorbell_error", team=slug, error=f"{type(e).__name__}: {str(e)[:120]}")

    # ------------------------------------------------------------------ RM-6: asleep and awake
    def _report_asleep(self, agent_id: str, asleep: bool) -> bool:
        """Tell the hub; a report that does not arrive is made up for by the next look (`wake_sleepers`). False: it did not."""
        try:
            self.api.set_asleep(self.host, agent_id, asleep)
        except Exception as e:  # noqa: BLE001  a hub that is down is no ApiError, and must not stop an opening half way
            self.log("sleep_report_failed", member=agent_id, error=str(e)[:120])
            return False
        return True

    def _forget_asleep(self, spec: TeamSpec, *agents: str) -> bool:
        """They are not asleep any more (opened, stopped by hand, or the whole team started or stopped). False: the hub has not
        heard of it yet."""
        mem = self.reg.memory(spec.slug)
        gone = [a for a in agents if mem.get("asleep", {}).pop(a, None) is not None]
        if not gone:
            return True
        for a in gone:
            mem.get("wake_failed", {}).pop(a, None)
            mem.get("wake_waiting", {}).pop(a, None)
        self.reg.save_memory(spec.slug, mem)
        return all([self._report_asleep(a, False) for a in gone])  # a list: every one is told

    def _owe_ring(self, spec: TeamSpec, agent: str, owed: bool = True) -> None:
        """Written down BEFORE a sleeper is opened: its ring must not live only in this process."""
        mem = self.reg.memory(spec.slug)
        if owed:
            mem.setdefault("ring_owed", {})[agent] = self.clock()
        elif mem.get("ring_owed", {}).pop(agent, None) is None:
            return
        self.reg.save_memory(spec.slug, mem)

    def _ring_owed(self, members: dict[str, tuple[TeamSpec, Member, str]]) -> None:
        """Opened, but its ring is not known to have arrived (this supervisor is new, or the hub was away): ring until it has.
        One ring too many only makes it look at an empty inbox."""
        for agent, (spec, m, status) in members.items():
            mem = self.reg.memory(spec.slug)
            since = mem.get("ring_owed", {}).get(agent)
            if since is None or agent in mem.get("asleep", {}):
                continue
            done = self.clock() - since >= RING_OWED_S or agent in mem.get("stopped_members", [])
            if not done and status == "running" and self.launcher.member_alive(spec, m):
                result = self._ring_one(spec, m)
                self.log("ring_again", team=spec.slug, member=agent, result=result)
                done = result == "rung"
                if not done:  # a start nobody waited for may stand at one of the questions that may be answered
                    dialogs.answer_once(
                        self.t.pane(spec.tmux_session, m.window, 40),
                        lambda k, s=spec, x=m: self.t.key(s.tmux_session, x.window, k),
                    )
            if done:
                self._owe_ring(spec, agent, False)

    def sleep_member(self, spec: TeamSpec, m: Member) -> bool:
        """Close ONE member to sleep: remembered here first, so no crash check opens it again, then closed and checked by
        process, then the hub is told. False: not done (never an adopted member's, and nothing while the manager is paused).
        Call it only where nobody holds the team's memory: `tick` keeps a copy and would save over the mark."""
        if spec.observed(m) or resource_control.paused(self.reg.base):
            return False
        mem = self.reg.memory(spec.slug)
        mem.setdefault("asleep", {})[m.agent_id] = self.clock()
        mem.get("ring_owed", {}).pop(m.agent_id, None)
        self.reg.save_memory(spec.slug, mem)
        try:
            self.launcher.stop_member(spec, m)
        except launcher.NotChecked:
            pass  # its window is closed
        except launcher.StopIncomplete:
            mem = self.reg.memory(spec.slug)
            mem.get("asleep", {}).pop(m.agent_id, None)
            self.reg.save_memory(spec.slug, mem)
            raise
        self._report_asleep(m.agent_id, True)
        self.log("asleep", team=spec.slug, member=m.agent_id)
        return True

    def _sleep_on_command(self, spec: TeamSpec, m: Member, status: str) -> str:
        """RM-6 step 3a: "" when this one member was closed to sleep, else why not, in words. Everything is asked now, of the
        hub and of this machine, never taken from a practice line."""
        if status != "running":
            return f"not put to sleep: the team is {status}"
        if resource_control.paused(self.reg.base):
            return "not put to sleep: the resource manager is paused"
        if refresh.releasing(jobs.state_dir()):
            return "not put to sleep: a deploy is at work"
        mem = self.reg.memory(spec.slug)
        if m.agent_id in mem.get("asleep", {}):
            return "not put to sleep: it is asleep already"
        if m.agent_id in mem.get("stopped_members", []):
            return "not put to sleep: it is stopped"
        try:
            why = self.api.sleep_reasons(self.host, m.agent_id)
        except HUB_AWAY as e:
            return f"not put to sleep: the hub could not be asked ({str(e)[:80]})"
        # the screen and the processes last: a turn that began while the hub was asked is still seen
        why = [*why, *self._holds(spec, m)]
        if why:
            return "not put to sleep: " + "; ".join(why)
        try:
            done = self.sleep_member(spec, m)
        except launcher.StopIncomplete as e:
            return f"not put to sleep: {str(e)[:200]}"
        return (
            "" if done else "not put to sleep: an adopted member, or the resource manager is paused"
        )

    def _restart_on_command(self, spec: TeamSpec, m: Member, status: str) -> str:
        """MEMBER-RESTART: "" when this one member is queued to start again (new launch settings reach it only then), else why not.
        It is queued, not restarted here: the tick does that at the first moment `_holds` finds nothing against it."""
        if spec.observed(m):
            return "not restarted: an adopted team's own member is never restarted from the hub"
        if m.agent_id == spec.lead.agent_id:
            return "not restarted: the lead is not restarted this way"
        if status != "running":
            return f"not restarted: the team is {status}"
        mem = self.reg.memory(spec.slug)
        if m.agent_id in mem.get("asleep", {}):
            return "not restarted: it is asleep, and starts with new settings when it wakes"
        if m.agent_id in mem.get("stopped_members", []):
            return "not restarted: it is stopped"
        for key in ("restart_at_idle", "restart_asked"):
            mem[key] = [*(a for a in mem.get(key, []) if a != m.agent_id), m.agent_id]
        mem.setdefault("restart_wait", {})[m.agent_id] = {"at": self.clock(), "told": False}
        self.reg.save_memory(spec.slug, mem)
        self.log("member_restart_queued", team=spec.slug, member=m.agent_id)
        return ""

    def _say_if_held(self, spec: TeamSpec, m: Member, mem: dict[str, Any], status: str) -> None:
        """An asked restart that has waited for hours: the team's lead is told once, with what holds it now."""
        got = mem.setdefault("restart_wait", {}).setdefault(m.agent_id, {"at": self.clock(), "told": False})  # fmt: skip
        waited = self.clock() - float(got["at"])
        if status != "running" or got["told"] or waited < RESTART_HELD_TELL_S:
            return
        why = [words for _, words in self._held_now(spec, m)]
        if refresh.releasing(jobs.state_dir()):
            why.append("a release is running")
        if not self.launcher.token_available(spec, m):
            why.append("its hub token is not there to start it with")
        if not why:
            return  # nothing against it: it restarts in this pass or the next
        try:
            self.api.send_dm(
                spec.lead.agent_id,
                f"The restart asked for {m.agent_id} has waited {int(waited // 3600)} h: {'; '.join(why)}. It still happens by "
                "itself at the first moment nothing is lost; this is said once.",
                {"kind": "team_restart_held", "team_id": spec.slug, "agent_id": m.agent_id},
            )
        except HUB_AWAY as e:
            self.log("restart_held_alert_failed", team=spec.slug, member=m.agent_id, error=str(e))
            return
        got["told"] = True
        self.log("restart_held_alert", team=spec.slug, member=m.agent_id)

    def _may_restart(self, spec: TeamSpec, m: Member, mem: dict[str, Any], status: str) -> bool:
        """A planned restart (a model change, or one asked for) ends what the member runs in the background and empties its input
        box: never with something typed, a dialog, a command, job or timer of its own, or a deploy at work. One that was asked for
        waits as a sleep command does: its conversation still too."""
        asked = m.agent_id in mem.get("restart_asked", [])
        if (asked and status != "running") or refresh.releasing(jobs.state_dir()):
            return False
        # a model change has never waited for a quiet conversation, and a member that has said nothing loses nothing to it. Its
        # quiet time is 0, not skipped alone: a timer is only looked for once the conversation counts as quiet
        passed = () if asked else ("noresume", "talk")
        held = self._held_now(spec, m, COMMAND_QUIET_S if asked else 0.0)
        return not [code for code, _ in held if code not in passed]

    def _restart_queued(self, spec: TeamSpec, m: Member, mem: dict[str, Any]) -> None:
        """Start a queued member again, with its files written anew, in the session it is in (the recorded one: `/clear` changes it).
        Nothing is closed unless the new start can get its token; it stays queued when the start says "not now"."""
        if not self.launcher.token_available(spec, m):
            return
        sid = identity.restorable_session(
            launcher.member_dir(spec, m), m.session_id, self._transcript
        )
        asked = m.agent_id in mem.get("restart_asked", [])
        if asked and not sid:
            return
        if not self.launcher.start_member(spec, replace(m, session_id=sid or m.session_id)):
            return
        for key in ("restart_at_idle", "restart_asked"):
            mem[key] = [a for a in mem.get(key, []) if a != m.agent_id]
        if asked:  # `hub-card restart`, asked again, reads it
            mem.setdefault("restarted", {})[m.agent_id] = time.time()
        self.launcher.settle_member(spec, m)
        self.log("asked_restart" if asked else "model_restart", team=spec.slug, member=m.agent_id)

    # ------------------------------------------------------------------ RM-3: a session that has grown is started again
    def _renew_pick(self, spec: TeamSpec, mem: dict[str, Any], status: str, now: float) -> str:
        """The one member queued for a new start now, "" for none (`resources/renew.py` says when)."""
        base = self.reg.base
        if (
            status != "running"
            or now - self._renew_at.get(spec.slug, 0.0) < renew.LOOK_S
            or not resource_control.on_for(base, "refresh", spec.slug, spec.lead.agent_id)
            or resource_control.paused(base)
        ):
            return ""
        self._renew_at[spec.slug] = now
        done = renew.load(base)
        still_open = isinstance(done["open"], dict) and now - float(done["open"]["at"]) < 6 * renew.GAP_S  # fmt: skip
        if still_open or now - done["last"] < renew.GAP_S or mem.get("restart_at_idle"):
            return ""
        if refresh.releasing(jobs.state_dir()):
            return ""
        busy = {*mem.get("ops", {}), *mem.get("stopped_members", []), *mem.get("asleep", {}), *mem.get("ring_owed", {})}  # fmt: skip
        procs, grown = self.procs(), []
        for m in spec.members:
            if spec.observed(m) or m.agent_id in busy or not renew.may_ever(m.agent_id, spec.lead.agent_id):  # fmt: skip
                continue
            if now - float(done["members"].get(m.agent_id) or 0) < renew.AGAIN_S:
                continue
            claude = self._proc(spec, m, procs)
            size = host_metrics.footprint_of(claude.pid) if claude else None
            if size is not None and size >= refresh.SESSION_BYTES:
                grown.append((size, m))
        for size, m in sorted(grown, key=lambda x: -x[0]):
            sid = identity.restorable_session(launcher.member_dir(spec, m), m.session_id, self._transcript)  # fmt: skip
            why = self._renew_held(spec, m, sid)
            if why != self._renew_said.get(m.agent_id):
                self._renew_said[m.agent_id] = why
                if why:
                    self.log("refresh_held", team=spec.slug, member=m.agent_id, why=why[:200])
            # asked last: a pause that came while the hub was asked
            if why or not sid or resource_control.paused(base):
                continue
            renew.taken(base, m.agent_id, spec.slug, size, sid, now)
            for key in ("restart_at_idle", "restart_asked"):
                mem[key] = [*mem.get(key, []), m.agent_id]
            return m.agent_id
        return ""

    def _renew_held(self, spec: TeamSpec, m: Member, sid: str | None) -> str:
        """Why this member is not started again now; "" when nothing is against it."""
        talk = self._transcript(sid) if sid else None
        here = [words for _, words in self._held_now(spec, m, refresh.QUIET_S)]
        if talk is not None:
            plan = spec.team_dir / f"RESUME_PLAN-{m.agent_id}.md"
            here += [w for w in [renew.handoff(plan, refresh.last_word(talk))] if w]
        if here:
            return "; ".join(here)
        try:
            return "; ".join(self.api.sleep_reasons(self.host, m.agent_id))
        except HUB_AWAY as e:
            return f"the hub could not be asked ({type(e).__name__})"

    def _renew_settle(self, agent: str, mem: dict[str, Any], now: float) -> None:
        """After the pass: closed and opened again, or nothing happened and it does not stay queued."""
        if agent not in mem.get("restart_asked", []):
            return
        for key in ("restart_at_idle", "restart_asked"):
            mem[key] = [a for a in mem.get(key, []) if a != agent]
        mem.get("restart_wait", {}).pop(agent, None)
        renew.put_off(self.reg.base, agent, now)
        self.log("refresh_put_off", member=agent)

    def _renew_look(self, spec: TeamSpec, mem: dict[str, Any], status: str, now: float) -> None:
        """Did the last one come back in its conversation, and what did it free? Also while paused or switched off."""
        base = self.reg.base
        done = renew.load(base)
        was = done["open"]
        if not isinstance(was, dict) or was.get("team") != spec.slug or now - float(was["at"]) < renew.SEEN_S:  # fmt: skip
            return
        agent = str(was["agent"])
        m = next((x for x in spec.members if x.agent_id == agent), None)
        if m is None or status != "running" or agent in mem.get("stopped_members", []) or agent in mem.get("asleep", {}):  # fmt: skip
            renew.save(base, {**done, "open": None})  # closed by somebody since: nothing to judge
            return
        claude = self._proc(spec, m, self.procs())
        size = host_metrics.footprint_of(claude.pid) if claude else None
        back = claude is not None and size is not None and identity.session_of(claude.command) == was["session"]  # fmt: skip
        if not back and now - float(was["at"]) < renew.GONE_S:
            return
        before = int(was["bytes"])
        if back and size is not None:
            renew.save(base, {**done, "open": None})
            renew.note(base, f"refreshed {agent}: {renew.mb(before)} to {renew.mb(size)} MB, same conversation", before - size, now)  # fmt: skip
            self.log("refreshed", team=spec.slug, member=agent, before_mb=renew.mb(before), after_mb=renew.mb(size))  # fmt: skip
            return
        lead = spec.lead.agent_id
        resource_control.join(base, "refresh", spec.slug, lead, lead, False)
        try:
            self.api.send_dm(
                lead,
                f"{agent} was started again because its session had grown, and is not back in its conversation after "
                f"{int(renew.GONE_S // 60)} minutes. Please look at it. Your team is off the refresh list until you join it again.",
                {"kind": "team_refresh_failed", "team_id": spec.slug, "agent_id": agent},
            )
        except HUB_AWAY as e:  # it stays open for an hour, so a later look says it
            self.log("refresh_untold", team=spec.slug, member=agent, error=str(e)[:120])
            if now - float(was["at"]) < 6 * renew.GAP_S:
                return
        renew.save(base, {**done, "open": None})
        renew.note(base, f"{agent} did not come back after its refresh: its team is off the list", 0, now)  # fmt: skip
        self.log("refresh_failed", team=spec.slug, member=agent)

    def _holds(self, spec: TeamSpec, m: Member) -> list[str]:
        """What this machine sees against closing the member now: the practice log's own look, made fresh."""
        return [words for _, words in self._held_now(spec, m)]

    def _held_now(
        self, spec: TeamSpec, m: Member, quiet_s: float = COMMAND_QUIET_S
    ) -> list[tuple[str, str]]:
        """The same, each with its code."""
        procs = self.procs()
        claude = self._proc(spec, m, procs)
        if claude is None:
            return [("claude", "its claude was not found, so nothing can be said about it")]
        member_dir = launcher.member_dir(spec, m)
        sid = identity.restorable_session(member_dir, m.session_id, self._transcript)
        candidate = refresh.Candidate(m.agent_id, spec.tmux_session, m.window, claude.pid, 0, claude.age_s, member_dir, m.session_id)  # fmt: skip
        held, _ = refresh.held(
            candidate, self._box(spec, m), procs, refresh.queued_jobs(jobs.state_dir()),
            self._transcript(sid) if sid else None, self.clock(), quiet_s,
        )  # fmt: skip
        return held

    def _sleepers_here(self) -> dict[str, tuple[TeamSpec, Member, str]]:
        """Every member of a team on this host, with its team's status: {agent: (spec, member, status)}."""
        out: dict[str, tuple[TeamSpec, Member, str]] = {}
        for slug in self.reg.slugs():
            if loaded := self.reg.load(slug):
                spec, status = loaded
                if self.unseen(spec):
                    continue
                out |= {m.agent_id: (spec, m, status) for m in spec.members}
        return out

    def wake_sleepers(self) -> None:
        """Open the sleepers the hub has a reason for, `WAKE_AT_ONCE` at a time, in the hub's order (most urgent first); and
        put right what either side did not hear: one the hub does not know of, one it still thinks asleep though it runs."""
        ask = getattr(getattr(self, "api", None), "sleepers", None)
        if ask is None:
            return
        now = self.clock()
        members = self._sleepers_here()
        mine = {
            a: (spec, m, status)
            for a, (spec, m, status) in members.items()
            if a in self.reg.memory(spec.slug).get("asleep", {})
        }
        owed = any(
            a in self.reg.memory(spec.slug).get("ring_owed", {})
            for a, (spec, _, _) in members.items()
        )
        if now - self._asked_sleepers < (WAKE_POLL_S if mine or owed else WAKE_IDLE_POLL_S):
            return
        self._asked_sleepers = now
        try:
            said = [s for s in ask(self.host) if s.get("agent") in members]
        except Exception:  # noqa: BLE001  hub down: they sleep on, the next look tries again
            return
        # remembered as asleep but running (opened by hand, or this supervisor ended between the mark and the close): it is
        # awake. Never reported asleep (the hub would hold its rings) and never opened "again" beside or over itself
        for agent, (spec, m, _) in list(mine.items()):
            if self.launcher.member_alive(spec, m):
                self._forget_asleep(spec, agent)
                del mine[agent]
        self._ring_owed(
            members
        )  # only now: the hub answers, so what the ring asks it to read can be read
        known = {s["agent"] for s in said}
        for agent in mine.keys() - known:
            self._report_asleep(agent, True)
        for agent in known - mine.keys():
            spec, m, _ = members[agent]
            if self.launcher.member_alive(spec, m):
                self._report_asleep(agent, False)
        due: list[tuple[TeamSpec, Member, str]] = []
        for s in said:
            if not s.get("wake") or s["agent"] not in mine:
                continue
            spec, m, status = mine[s["agent"]]
            failed = self.reg.memory(spec.slug).get("wake_failed", {}).get(m.agent_id, {})
            if status != "running" or (
                failed.get("n", 0) >= 2 and now - failed["at"] < WAKE_RETRY_S
            ):
                continue
            due.append((spec, m, str(s["wake"])))
            if len(due) == WAKE_AT_ONCE:
                break
        if due:
            self.open_sleepers(due)

    def open_sleepers(self, due: list[tuple[TeamSpec, Member, str]]) -> None:
        """The same conversations come back, side by side, then the ring: the recorded session (it changes at `/clear`), as a
        crash restart picks it; launch.sh adds --resume and Remote Control as it was."""
        opened = []
        for spec, m, why in due:
            sid = identity.restorable_session(
                launcher.member_dir(spec, m), m.session_id, self._transcript
            )
            taken = (
                self._session_in_use(spec, m, sid, self.procs(), transcript_too=False)
                if sid
                else ""
            )
            if taken:  # resumed by hand somewhere: a second process would corrupt it; the unread alarm tells of the wait
                self.log("wake_skipped", team=spec.slug, member=m.agent_id, reason=taken)
                continue
            self._owe_ring(spec, m.agent_id)
            if self.launcher.start_member(spec, replace(m, session_id=sid or m.session_id)):
                opened.append((spec, m, why))
            else:
                self._wake_not_started(spec, m)
        up = [(spec, m, why) for spec, m, why in opened if self.launcher.settle_member(spec, m)]
        for spec, m, _ in opened:
            if not any(m.agent_id == other.agent_id for _, other, _ in up):
                self._close_again(spec, m)
                self._wake_failed(spec, m)
        for spec, m, why in up:
            told = self._forget_asleep(spec, m.agent_id)  # the hub lifts its hold on rings first
            rung = self._ring_one(spec, m)
            if (
                rung == "rung" and told
            ):  # else it stays owed: a member cannot read from a hub that is away
                self._owe_ring(spec, m.agent_id, False)
            self.log("woken", team=spec.slug, member=m.agent_id, why=why, ring=rung)

    def _close_again(self, spec: TeamSpec, m: Member) -> None:
        """A start that did not come up leaves nothing running: a window stuck on the way would count as awake."""
        try:
            self.launcher.stop_member(spec, m)
        except (launcher.NotChecked, launcher.StopIncomplete) as e:
            self.log("wake_close_failed", team=spec.slug, member=m.agent_id, error=str(e)[:120])

    def _wake_not_started(self, spec: TeamSpec, m: Member) -> None:
        """No window yet. Mostly "not now", tried again at the next look; only a wait that lasts counts as a failed start."""
        mem = self.reg.memory(spec.slug)
        waiting = mem.setdefault("wake_waiting", {})
        late = self.clock() - waiting.setdefault(m.agent_id, self.clock()) >= NOT_STARTED_S
        if late:
            waiting.pop(m.agent_id)
        self.reg.save_memory(spec.slug, mem)
        if late:
            self._wake_failed(spec, m)

    def _wake_failed(self, spec: TeamSpec, m: Member) -> None:
        """A start that did not come up. The second one is told, once: to the lead and to Ayman."""
        mem = self.reg.memory(spec.slug)
        got = mem.setdefault("wake_failed", {}).setdefault(m.agent_id, {"n": 0})
        got["n"], got["at"] = got["n"] + 1, self.clock()
        self.reg.save_memory(spec.slug, mem)
        self.log("wake_failed", team=spec.slug, member=m.agent_id, tries=got["n"])
        if got["n"] != 2:
            return
        lead = spec.lead.agent_id
        text = (
            f"{m.agent_id} ({m.role_title}) is asleep and does not open: two starts failed. A message for it waits. Its window "
            f"would be {spec.tmux_session}:{m.window}; it is tried again every {int(WAKE_RETRY_S / 60)} minutes, with no "
            "further word from here: the alarm for unread messages follows if it stays closed."
        )
        data = {"kind": "team_wake_failed", "team_id": spec.slug, "agent_id": m.agent_id}
        for to in ["ayman"] if lead == m.agent_id else [lead, "ayman"]:
            try:
                self.api.send_dm(to, text, data)
            except HUB_AWAY as e:
                self.log("wake_alert_failed", team=spec.slug, member=m.agent_id, error=str(e))

    def handle_runs(self) -> None:
        try:
            runs = self.api.list_requested_runs(self.host)
        except HUB_AWAY as e:
            if str(e) != self._poll_error:  # polled every second: a hub that is down is said once
                self.log("runs_poll_failed", error=str(e))
            self._poll_error = str(e)
            return
        self._poll_error = ""
        for run in runs:
            rid = str(run.get("id", ""))
            try:
                self.api.claim_run(rid, "team-supervisor@" + self.host)
            except ApiError:
                continue  # another engine won the claim (or it is gone)
            try:
                self._execute(rid, str(run.get("action", "")))
            except Exception as e:  # noqa: BLE001  a bad run must never kill the supervisor
                self.log("run_error", run=rid, error=f"{type(e).__name__}: {str(e)[:120]}")
                try:
                    self.api.finish_run(rid, "failed", None, f"{type(e).__name__}: {str(e)[:200]}")
                except ApiError:
                    pass

    def _execute(self, rid: str, action: str) -> None:
        payload = self.api.get_spec(rid)
        slug = str((payload.get("team") or {}).get("id") or "")
        if action == "create":
            out = self.prov.create(rid, payload)
            self.api.finish_run(
                rid,
                "succeeded" if out.ok else "failed",
                "running" if out.ok else "failed",
                "" if out.ok else f"{out.failed_step}: {out.detail}",
            )
            self.log("run_done", run=rid, action=action, ok=out.ok, step=out.failed_step)
            return
        pre = self.reg.load(slug) if slug else None
        if pre is not None and pre[0].adopted and action in ("archive", "delete"):
            # nothing to stop, revoke or wipe: the windows, identities and directory belong to the running team
            for m in pre[0].members:
                if m.managed:  # the ones added from the console are the host's: stopped and revoked
                    self._retire(pre[0], m)
            self.reg.set_status(slug, "archived")
            self.api.finish_run(rid, "succeeded", "archived", "")
            self.log("run_done", run=rid, action=action, ok=True, adopted=True)
            return
        if (
            action in ("archive", "delete")
        ):  # archive = stop + revoke + Keychain + charter kept; delete adds the confirmed directory removal
            run = payload.get("run") or {}
            raw = run.get("options")
            opts: dict[str, Any] = raw if isinstance(raw, dict) else {}
            out = self.teardown.run(
                rid,
                slug,
                payload,
                delete=action == "delete",
                confirm=opts.get("confirm_delete") is True,
            )
            self.api.finish_run(
                rid,
                "succeeded" if out.ok else "failed",
                "archived" if out.ok else None,
                "" if out.ok else f"{out.failed_step}: {out.detail}",
            )
            self.log("run_done", run=rid, action=action, ok=out.ok, step=out.failed_step)
            return
        loaded = self.reg.load(slug)
        if (
            loaded is not None
            and loaded[0].adopted
            and action in ("start", "stop", "pause", "resume")
        ):
            self._finish(
                rid,
                "an adopted team is only observed: start/stop/pause/resume are not done by the host",
                action,
            )
            return
        if action == "edit":
            self._finish(rid, self.apply_edit(rid, payload), "edit")
            return
        if (
            loaded is None
        ):  # start of a team this host never provisioned (or lost state): rebuild from the hub's spec
            out = self.prov.create(rid, payload)
            self.api.finish_run(
                rid,
                "succeeded" if out.ok else "failed",
                "running" if out.ok else "failed",
                "" if out.ok else f"{out.failed_step}: {out.detail}",
            )
            return
        spec, was = loaded
        if action in ("member_stop", "member_resume", "member_sleep", "member_restart"):
            self._member_action(rid, spec, action, payload)
            return
        if action == "start":
            self.start_team(spec)
            self._finish(rid, "", "start", "running")
        elif action == "stop":
            try:
                self.stop_team(spec)
            except (
                launcher.StopIncomplete
            ) as e:  # loud: the team is NOT stopped, and the console says why
                self.log("stop_incomplete", team=spec.slug, error=str(e)[:200])
                # the hub must not mark the team failed: it is still up, so Stop stays offered
                self._finish(rid, str(e)[:300], "stop", self.reg.status(spec.slug) or "running")
                return
            self._finish(rid, "", "stop", "stopped")
        elif action == "pause":
            self.pause_team(spec, "manual", 0.0)
            self._finish(rid, "", "pause", "paused")
        elif action == "resume":
            if (
                was == "stopped"
            ):  # a stopped team has nothing open: resume = bring the same members back (--resume)
                self.start_team(spec)
            else:
                self.resume_team(spec)
            self._finish(rid, "", "resume", "running")
        else:
            self._finish(rid, f"unknown action {action[:20]!r}", action)

    def _member_action(
        self, rid: str, spec: TeamSpec, action: str, payload: dict[str, Any]
    ) -> None:
        """TEAMS-MEMBER-STOP: stop, resume, sleep or restart ONE member (options.member = its agent id). The team's own status never
        changes."""
        raw = (payload.get("run") or {}).get("options")
        who = str((raw if isinstance(raw, dict) else {}).get("member") or "")
        m = next((x for x in spec.members if x.agent_id == who), None)
        status = self.reg.status(spec.slug) or "running"
        if m is None:
            self._finish(rid, f"{who[:60] or 'that member'} is not in this team", action, status)
        elif action == "member_sleep":
            self._finish(rid, self._sleep_on_command(spec, m, status), action, status)
        elif action == "member_restart":
            why = self._restart_on_command(spec, m, status)
            held = [] if why else self._holds(spec, m)
            note = f"queued; held now by: {'; '.join(held)}"[:300] if held else ""
            self._finish(rid, why, action, status, note)
        elif status == "stopped":
            self._finish(rid, "the team is stopped: resume the whole team first", action, status)
        elif action == "member_stop":
            try:
                self.stop_member(spec, m)
            except (
                launcher.StopIncomplete
            ) as e:  # loud: it is NOT stopped, and the console says why
                self.log("stop_incomplete", team=spec.slug, member=who, error=str(e)[:200])
                self._finish(rid, str(e)[:300], action, status)
                return
            self._finish(rid, "", action, status)
        else:
            ok = self.resume_member(spec, m)
            self._finish(rid, "" if ok else f"{who}: the window did not open", action, status)

    def _finish(
        self, rid: str, error: str, action: str, team_status: str | None = None, note: str = ""
    ) -> None:
        self.api.step(rid, action, "failed" if error else "ok", error or note or "done")
        self.api.finish_run(rid, "failed" if error else "succeeded", team_status, error)
        self.log("run_done", run=rid, action=action, ok=not error)

    # ------------------------------------------------------------------ actions
    def start_team(self, spec: TeamSpec) -> None:
        if why := accounts.not_ready(spec.policies.claude_account):
            raise SpecError(why)  # before anything is marked as running
        (spec.team_dir / "PAUSE").unlink(missing_ok=True)
        self.reg.set_status(spec.slug, "running")
        mem = self.reg.memory(spec.slug)
        mem.pop("paused", None)
        mem.pop("stopped_members", None)  # a team Start brings every member back
        slept = list(mem.pop("asleep", {}))
        mem.pop("wake_failed", None)
        mem.pop("unchecked_members", None)
        mem.pop("stop_unchecked", None)
        mem.pop("restart_at_idle", None)  # every member starts afresh here
        mem.pop("restart_asked", None)
        self.reg.save_memory(spec.slug, mem)
        for agent in slept:
            self._report_asleep(agent, False)
        self.launcher.launch(spec)
        self.launcher.show_team(spec)

    def stop_member(self, spec: TeamSpec, m: Member) -> None:
        """TEAMS-MEMBER-STOP: remembered as stopped FIRST (so a crash check in between does not restart it), then closed and verified by
        process. When it cannot be closed the memory is dropped again: it is still running, and Stop stays offered."""
        self._forget_asleep(spec, m.agent_id)  # stopped by hand: no message opens it
        mem = self.reg.memory(spec.slug)
        mem["stopped_members"] = sorted({*mem.get("stopped_members", []), m.agent_id})
        self.reg.save_memory(spec.slug, mem)
        try:
            self.launcher.stop_member(spec, m)
        except launcher.NotChecked:  # its window is closed: it stays stopped, and is checked again
            mem = self.reg.memory(spec.slug)
            mem["unchecked_members"] = sorted({*mem.get("unchecked_members", []), m.agent_id})
            self.reg.save_memory(spec.slug, mem)
            raise
        except launcher.StopIncomplete:
            self._member_still_runs(spec, m)
            raise

    def _member_still_runs(self, spec: TeamSpec, m: Member) -> None:
        mem = self.reg.memory(spec.slug)
        for key in ("stopped_members", "unchecked_members"):
            mem[key] = [a for a in mem.get(key, []) if a != m.agent_id]
        self.reg.save_memory(spec.slug, mem)

    def _check_stops(self, spec: TeamSpec) -> bool:
        """PS-UNKNOWN: a stop that `ps` could not verify is still wanted, so it is done again until `ps` answers. True = the whole
        team's stop was open (nothing of the team is supervised in this pass)."""
        mem = self.reg.memory(spec.slug)
        if mem.get("stop_unchecked"):
            try:
                self.launcher.stop(spec)
            except launcher.NotChecked:
                return True
            except launcher.StopIncomplete as e:  # checked: something runs, so it is not stopped
                self._forget_team_stop(spec)
                self.log("stop_incomplete", team=spec.slug, error=str(e)[:200])
                return False
            self._forget_team_stop(spec)
            self.reg.set_status(spec.slug, "stopped")
            self.log("stop_checked", team=spec.slug)
            return True
        for m in spec.members:
            if m.agent_id not in mem.get("unchecked_members", []):
                continue
            try:
                self.launcher.stop_member(spec, m)
            except launcher.NotChecked:
                continue
            except launcher.StopIncomplete as e:
                self._member_still_runs(spec, m)
                self.log("stop_incomplete", team=spec.slug, member=m.agent_id, error=str(e)[:200])
                continue
            done = self.reg.memory(spec.slug)
            done["unchecked_members"] = [a for a in done["unchecked_members"] if a != m.agent_id]
            self.reg.save_memory(spec.slug, done)
            self.log("stop_checked", team=spec.slug, member=m.agent_id)
        return False

    def _forget_team_stop(self, spec: TeamSpec) -> None:
        mem = self.reg.memory(spec.slug)
        if mem.pop("stop_unchecked", None):
            self.reg.save_memory(spec.slug, mem)

    def resume_member(self, spec: TeamSpec, m: Member) -> bool:
        """The same session comes back (launch.sh uses --resume when the transcript exists). False when the window did not open."""
        self._forget_asleep(spec, m.agent_id)
        mem = self.reg.memory(spec.slug)
        for key in ("stopped_members", "unchecked_members", "restart_at_idle", "restart_asked"):
            mem[key] = [a for a in mem.get(key, []) if a != m.agent_id]
        self.reg.save_memory(spec.slug, mem)
        return not self.launcher.launch(spec, [m]).failed

    def stop_team(self, spec: TeamSpec) -> None:
        """Ask busy members to checkpoint, give them a short window to reach a boundary, then end the session. RESUME_PLANs are the
        state: nothing else needs saving, and start brings every member back with --resume."""
        busy = [
            m
            for m in spec.members
            if self.launcher.member_alive(spec, m) and not self._idle(spec, m, 1)
        ]
        self._ask_then_wait(spec, busy)
        self._forget_asleep(
            spec, *(m.agent_id for m in spec.members)
        )  # a stopped team has no sleepers
        for m in spec.members:
            self._owed(spec, m).unlink(missing_ok=True)
        try:
            self.launcher.stop(spec)
        except launcher.NotChecked:  # the session is closed: the next passes check, never restart
            mem = self.reg.memory(spec.slug)
            mem["stop_unchecked"] = True
            self.reg.save_memory(spec.slug, mem)
            raise
        self._forget_team_stop(spec)
        self.reg.set_status(spec.slug, "stopped")

    def pause_team(self, spec: TeamSpec, reason: str, resume_at: float) -> None:
        """§5 usage mechanics: tell each busy member to checkpoint and stop at a boundary, write PAUSE (the pause gate denies real-work
        tools while it exists), and resume at `resume_at` (0 = a manual pause: only an explicit resume lifts it)."""
        now = self.clock()
        (spec.team_dir / "PAUSE").write_text(
            json.dumps({"reason": reason, "paused_at": now, "resume_at": resume_at})
        )
        for m in spec.members:
            if self.launcher.member_alive(spec, m) and not self._idle(spec, m, 1):
                self._tell(spec, m, PAUSE_TEXT, busy_ok=True)
        mem = self.reg.memory(spec.slug)
        mem["paused"] = {"reason": reason, "resume_at": resume_at, "at": now}
        self.reg.save_memory(spec.slug, mem)
        self.reg.set_status(spec.slug, "paused")
        self.log("team_paused", team=spec.slug, reason=reason, resume_at=resume_at)

    def resume_team(self, spec: TeamSpec) -> None:
        self._forget_team_stop(spec)  # Resume takes an unverified Stop back
        (spec.team_dir / "PAUSE").unlink(missing_ok=True)
        mem = self.reg.memory(spec.slug)
        mem.pop("paused", None)
        joined = set(mem.pop("start_on_resume", []))  # added while paused: never started yet
        self.reg.save_memory(spec.slug, mem)
        self.reg.set_status(spec.slug, "running")
        for m in spec.members:
            if self.launcher.member_alive(spec, m):
                self._tell(spec, m, RESUME_TEXT, busy_ok=True)
        if joined:
            self.launcher.launch(spec, [m for m in spec.members if m.agent_id in joined])
        self.log("team_resumed", team=spec.slug)

    def apply_edit(self, rid: str, payload: dict[str, Any]) -> str:
        """Edits after creation (§4 end): re-validate, create identities for new members, regenerate the charter, notify affected members,
        launch new members, retire removed ones, and restart a member whose model changed at its next idle moment. Returns an error text."""
        self.launcher.dev_channel = payload.get("team_dev_channel") is True
        self.launcher.pipeline_truth = payload.get("pipeline_truth") is True
        self.launcher.autocompact_pct = int(payload.get("team_autocompact_pct") or 0)
        try:
            d = spec_dict_from_hub(
                payload, self.api.list_directives(str((payload.get("team") or {}).get("id", "")))
            )
            d["run_id"] = rid
            new = parse_spec(d, self.roots)
        except (SpecError, ApiError) as e:
            return f"edit rejected: {e}"
        old_loaded = self.reg.load(new.slug)
        old = old_loaded[0] if old_loaded else None
        if old and not new.adopted and old.policies.claude_account != new.policies.claude_account:
            # the hub allows it for a stopped or failed team only: a window a failed one left open would stay on the old account
            self.launcher.stop(old)
        box: dict[str, Any] = {"spec": new}
        self.prov._identities(box)
        changed = charter.write_charter(new)
        launcher.install_bin(new)
        for m in new.members:
            launcher.write_member_files(
                new,
                m,
                self.launcher.hub_url,
                self.launcher.hub_repo,
                self.launcher.claude,
                self.launcher.token_cmd,
                dev_channel=self.launcher.dev_channel,
                autocompact_pct=self.launcher.autocompact_pct,
            )
        status = (self.reg.load(new.slug) or (new, "running"))[1]
        self.reg.save(new, status)
        old_ids = {m.agent_id: m for m in old.members} if old else {}
        mem = self.reg.memory(new.slug)
        down: list[str] = []  # added members that did not come up
        arrived, held = self._arrival(payload)
        if arrived:  # what was said of it here before it left counts no more
            for key in ("stopped_members", "unchecked_members"):
                mem[key] = [a for a in mem.get(key, []) if a != arrived]
            if held:
                mem["stopped_members"] = sorted({*mem["stopped_members"], arrived})
        for m in new.members:
            prev = old_ids.get(m.agent_id)
            if prev is None:
                if new.observed(m) or (held and m.agent_id == arrived):
                    continue  # stopped before it came: Resume starts it
                if status == "running":
                    down += self.launcher.launch(new, [m]).failed
                elif status == "paused":
                    mem.setdefault("start_on_resume", []).append(m.agent_id)
            elif (prev.model != m.model or prev.effort != m.effort) and not new.adopted:
                mem.setdefault("restart_at_idle", []).append(m.agent_id)
            elif changed and self.launcher.member_alive(new, m):
                try:
                    self.api.send_dm(
                        m.agent_id,
                        CHARTER_TEXT.format(what="hierarchy, role or policy edit"),
                        {"kind": "team_charter_updated", "team_id": new.slug},
                    )
                except ApiError:
                    pass
        if old:
            for m in old.members:
                if old.observed(m):
                    continue  # an adopted team's own member keeps its window and identity
                if m.agent_id not in {x.agent_id for x in new.members}:
                    self._retire(old, m)
        self.reg.save_memory(new.slug, mem)
        self.api.step(rid, "charter", "ok", f"{len(changed)} files regenerated")
        return f"added but not up: {', '.join(down)}" if down else ""

    @staticmethod
    def _arrival(payload: dict[str, Any]) -> tuple[str, bool]:
        """Who an edit run brought into this team (moved or brought back), and whether Ayman had stopped it."""
        raw = (payload.get("run") or {}).get("options")
        opts = raw if isinstance(raw, dict) else {}
        return str(opts.get("arrived") or ""), opts.get("stopped") is True

    def _retire(self, spec: TeamSpec, m: Member) -> None:
        """A member the host runs leaves: its session ends, and its identity must not outlive it (revoke; 404 = already gone) nor
        its Keychain item."""
        self._end_member(spec, m)
        try:
            self.api.revoke_agent(m.agent_id)
        except ApiError as e:
            if (
                e.status != 404
            ):  # still live on the hub: keep its Keychain item, so it is not a token nobody holds
                self.log("revoke_failed", member=m.agent_id, error=str(e))
                return
        self.prov.store.delete(m.agent_id)

    def _end_member(self, spec: TeamSpec, m: Member) -> None:
        """End one member's session the way a team stop does: a busy one is asked to checkpoint and given a short window first."""
        self._forget_asleep(spec, m.agent_id)  # RM-6: a member that leaves sleeps no more
        if self.launcher.member_alive(spec, m) and not self._idle(spec, m, 1):
            self._ask_then_wait(spec, [m])
        self._owed(spec, m).unlink(missing_ok=True)
        self.t.kill_window(spec.tmux_session, m.window)

    # ------------------------------------------------------------------ heartbeat (its own thread: tick() blocks on settle/stop)
    def heartbeat(self) -> bool:
        """Read-only member-state report for every team on this host. The main tick can sit for minutes inside a restart (settle_member
        waits up to 90 s per member) or a stop (45 s); the hub marks a team `down` after 90 s of silence, so this runs on its own thread."""
        now, worked, failed = self.clock(), 0, 0
        for slug in self.reg.slugs():
            loaded = self.reg.load(slug)
            if loaded is None:
                continue
            spec, status = loaded
            if status not in ("running", "paused", "stopped"):
                continue
            try:
                if spec.adopted:
                    self.observe(spec, status, now)
                    worked += 1
                    continue
                mem = self.reg.memory(slug)
                facts = []
                for m in spec.members:
                    if not self.launcher.member_alive(spec, m):
                        state = "down"  # the hub shows Stopped from the member's last stop run
                    elif status == "paused":
                        state = "paused"
                    elif mem.get("ops", {}).get(m.agent_id):
                        state = "compacting"
                    else:
                        state = "idle" if self._idle(spec, m, 1) else "busy"
                    facts.append(
                        {
                            "agent_id": m.agent_id,
                            "state": state,
                            "ctx_pct": self._pct(m, self._pane(spec, m))
                            if state != "down"
                            else None,
                            "at": _iso(now),
                        }
                    )
                self._report(spec, now, status, facts)
                worked += 1
            except Exception as e:  # noqa: BLE001  a heartbeat never raises
                failed += not hub_away(e)
                self.log("heartbeat_error", team=slug, error=f"{type(e).__name__}: {str(e)[:120]}")
        return worked > 0 or not failed  # one broken team does not make the others' reports nothing

    def start_heartbeat(self, every: float = REPORT_EVERY_S) -> threading.Thread:
        def loop() -> None:
            while True:
                time.sleep(every)
                try:
                    if self.heartbeat():
                        beats.beat(SERVICE, "members")
                except Exception as e:  # noqa: BLE001  the thread must not end: the next pass tries again
                    self.log("heartbeat_error", error=f"{type(e).__name__}: {str(e)[:120]}")

        t = threading.Thread(target=loop, daemon=True, name="team-heartbeat")
        t.start()
        return t

    # ------------------------------------------------------------------ this machine's health (TASK-203)
    def report_machine(self, collector: host_metrics.Collector) -> bool:
        """One report of this host's health with the supervisor's own token. Never raises: monitoring must not hurt supervising."""
        try:
            self.api.machine_metrics(
                self.host,
                {
                    **collector.collect(),
                    **self.guard_metrics(),
                    **self.queue_metrics(),
                    **self.resource_metrics(),
                    **self.signin_metrics(),
                },
            )
            beats.beat(SERVICE, "machine")
            return True
        except Exception as e:  # noqa: BLE001
            if hub_away(e):
                beats.beat(SERVICE, "machine")
            self.log("machine_report_failed", error=f"{type(e).__name__}: {str(e)[:120]}")
            return False

    def start_machine_reports(
        self, every: float = REPORT_EVERY_S, collector: host_metrics.Collector | None = None
    ) -> threading.Thread:
        """Its own thread: a slow command or an unreachable hub can never delay the supervisor loop or the heartbeat."""
        col = collector or host_metrics.Collector(host=self.host)
        self._collector = col

        def loop() -> None:
            while True:
                self.report_machine(col)
                time.sleep(every)

        t = threading.Thread(target=loop, daemon=True, name="machine-metrics")
        t.start()
        return t

    def say_accounts(self) -> None:
        """The health report now, with a new look at the accounts: what the last one says of them can be 5 minutes old."""
        if col := getattr(self, "_collector", None):
            self.signin.forget()
            self.report_machine(col)

    def signin_metrics(self) -> dict[str, Any]:
        """SIGNIN-FROM-HUB: this machine's accounts, for the hub's page. Never in the way of the report."""
        try:
            return {"accounts": self.signin.report()}
        except Exception as e:  # noqa: BLE001
            self.log("signin_report_failed", error=type(e).__name__)
            return {}

    def start_signins(self) -> threading.Thread:
        """Its own thread: a sign-in is followed every 2 s, whatever the main loop is busy with."""
        t = threading.Thread(target=self.signin.run, daemon=True, name="signins")
        t.start()
        return t

    # ------------------------------------------------------------------ what builds up on this machine (MEMORY-HISTORY)
    def resource_metrics(self) -> dict[str, Any]:
        """RESOURCE-MANAGER: what the resources program last wrote goes with the report, old or not (its `at` says which)."""
        reg = getattr(self, "reg", None)
        doc = resource_store.load(reg.base) if reg else None
        return {"resources": doc} if doc else {}

    def check_memory(self, collector: host_metrics.Collector) -> None:
        """One sample kept, and a warning when the machine stayed over a line. While the resources program samples, its lines
        are the history and only the warning stays here: never two samplers."""
        now = self.clock()

        def send(line: str, data: dict[str, Any]) -> None:
            """Room that runs short is the leads' to act on, on a machine where they can; Ayman hears when that one is about to
            stop, and all of their own Mac's: a plain message, which never rings the phone (attention.py: no class, no push)."""
            failed: Exception | None = None
            theirs = self.host.lower() not in history.leads_hosts()
            to = ("ayman",) if data["urgent"] or theirs else resource_control.approvers()
            for who in to:
                try:
                    self.api.send_dm(who, line, data)
                except Exception as e:  # noqa: BLE001  one of them unreachable: the other still hears it
                    failed = e
                else:
                    sent_to.append(who)
            if failed and not sent_to:
                raise failed

        sent_to: list[str] = []
        if resource_store.fresh(self.reg.base, now):
            newest = history.tail(self.reg.base / history.FILE)
            sent = history.warn(self.reg.base, self.host, newest, now, send)
        else:
            s = history.sample(collector, datetime.fromtimestamp(now, UTC))
            sent = history.check(self.reg.base, self.host, s, now, send)
        if sent:
            self.log("memory_warned", host=self.host)

    def start_memory_history(self, every: float = history.EVERY_S) -> threading.Thread:
        """Its own thread and collector: it must delay nothing, and nothing slow must delay it."""
        col = host_metrics.Collector(host=self.host)

        def loop() -> None:
            while True:
                try:
                    self.check_memory(col)
                    beats.beat(SERVICE, "memory")
                except Exception as e:  # noqa: BLE001  tried again next time
                    if hub_away(e):
                        beats.beat(SERVICE, "memory")
                    self.log("memory_check_failed", error=f"{type(e).__name__}: {str(e)[:120]}")
                time.sleep(every)

        t = threading.Thread(target=loop, daemon=True, name="memory-history")
        t.start()
        return t

    # ------------------------------------------------------------------ the cards behind agent-job's queue (RM-4)
    def write_job_line(self) -> bool:
        """`line.json` beside the queue: what the hub knows of each open card of this host's teams. Written only from an answer:
        with the hub away the old file ages, and after 15 minutes every job is "the rest"."""
        got = self.api.job_line(self.host)
        if not all(isinstance(got.get(k), dict) for k in ("cards", "branches", "members")):
            return False
        path = jobs.state_dir() / jobs.LINE_FILE
        tmp = path.with_suffix(f".{os.getpid()}")
        tmp.write_text(json.dumps({**got, "at": time.time()}))  # the clock agent-job reads it by
        tmp.replace(path)
        return True

    def start_job_line(self, every: float = 60.0) -> threading.Thread:
        """Its own thread: a hub that answers slowly must delay nothing else."""

        def loop() -> None:
            failed = ""
            while True:
                try:
                    self.write_job_line()
                    beats.beat(SERVICE, "jobs")
                    failed = ""
                except Exception as e:  # noqa: BLE001  tried again next time
                    if hub_away(e):
                        beats.beat(SERVICE, "jobs")
                    if type(e).__name__ != failed:  # once, not every minute of an outage
                        failed = type(e).__name__
                        self.log("job_line_failed", error=f"{failed}: {str(e)[:120]}")
                time.sleep(every)

        t = threading.Thread(target=loop, daemon=True, name="job-line")
        t.start()
        return t

    # ------------------------------------------------------------------ a test that waits here may run elsewhere (AWAY)
    def start_away(self) -> threading.Thread:
        """Its own thread: a slow hub, or a job of another machine that is being prepared, must delay nothing else."""
        carrier = away.Carrier(lambda body: self.api.away_jobs(self.host, body))

        def loop() -> None:
            failed = ""
            while True:
                wait = away.IDLE_S
                try:
                    wait = carrier.round()
                    failed = ""
                except Exception as e:  # noqa: BLE001  the jobs run where they wait; tried again next time
                    if type(e).__name__ != failed:
                        failed = type(e).__name__
                        self.log("away_jobs_failed", error=f"{failed}: {str(e)[:120]}")
                time.sleep(wait)

        t = threading.Thread(target=loop, daemon=True, name="away-jobs")
        t.start()
        return t

    # ------------------------------------------------------------------ the console's Pause for the resource manager (RM-7)
    def apply_pause_order(self) -> bool:
        """The console's button into this machine's pause file, which is what every action of the manager reads. With the hub
        away the file stands as it is, and the local command still changes it."""
        return resource_control.apply_order(
            self.reg.base, self.api.pause_order(self.host), time.time()
        )

    def start_pause_watch(self, every: float = 5.0) -> threading.Thread:
        def loop() -> None:
            failed = ""
            while True:
                try:
                    if self.apply_pause_order():
                        self.log(
                            "manager_pause_changed", paused=resource_control.paused(self.reg.base)
                        )
                    failed = ""
                except Exception as e:  # noqa: BLE001  tried again at once
                    if type(e).__name__ != failed:
                        failed = type(e).__name__
                        self.log("manager_pause_unread", error=f"{failed}: {str(e)[:120]}")
                time.sleep(every)

        t = threading.Thread(target=loop, daemon=True, name="manager-pause")
        t.start()
        return t

    # ------------------------------------------------------------------ this machine's free disk (DISK-HYGIENE)
    def check_disk(
        self,
        now: float,
        free: Callable[[], int] = disk_free,
        cause: Callable[[], str] = disk_cause,
    ) -> None:
        """One DM to Ayman (his Needs you) while the disk is low, by the rule of say_once; again after a day, and at once when it
        falls under 10 and under 5 GiB. The record is on disk: a restart does not say it again."""
        file = self.reg.base / "disk_alert.json"
        had, left = _record(file), free()
        if left >= DISK_CLEAR:
            _keep(file, had, say_once.good(had, now, clear=False).record)
        if left >= DISK_LOW:
            return
        level = 1 + sum(left < worse for worse in DISK_WORSE)
        said = say_once.bad(had, now, level=level, remind=DISK_REPEAT_S)
        if not said.tell:
            _keep(file, had, said.record)
            return
        line = f"Disk low on {self.host}: {left / 2**30:.1f} GiB free. {cause()}."
        self.api.send_dm("ayman", line, {"kind": "disk_low", "host": self.host})
        _keep(file, had, said.record)  # only once it was really sent
        self.log("disk_low", free=left)

    def check_build_room(self, now: float, free: Callable[[], int] = disk_free) -> None:
        """Under BUILD_ROOM_GB, before `agent-job` holds tests and builds (jobs.MIN_FREE_GB): the Agent Hub leads and the lead of every team that runs
        here are told, once a day, what may go and by whom. Nothing of Docker is ever cleared from here."""
        said = self.reg.base / "build_room.json"
        left = free()
        if left >= BUILD_ROOM_GB * 1e9:
            return
        try:
            last = float(json.loads(said.read_text())["at"])
        except (OSError, ValueError, KeyError, TypeError):
            last = 0.0
        if now - last < DISK_REPEAT_S:
            return
        try:  # the clean pass's own list of half an hour ago at most
            listed = json.loads((self.reg.base / "clean-report.json").read_text())
            rows = [str(x).split("\t") for x in listed["docker_listed_only"]["docker_by_its_count"]]
            cache = next((f", by Docker's count {r[2]} of it unused" for r in rows if r[0] == "Build Cache" and len(r) > 2), "")  # fmt: skip
        except (OSError, ValueError, KeyError, TypeError):
            cache = ""
        line = (
            f"Disk on {self.host}: {left / 1e9:.1f} GB free; under {jobs.MIN_FREE_GB} tests and builds wait. What may go is Docker's build cache{cache}: "
            "the lead whose builds filled it runs `docker builder prune --filter until=48h` (no -a), with nothing building, and "
            "lists `docker system df` before and after. Never an image or a volume."
        )
        running = [got[0].lead.agent_id for t in self.reg.slugs() if (got := self.reg.load(t)) and got[1] == "running"]  # fmt: skip
        told = False
        for who in dict.fromkeys([*resource_control.approvers(), *running]):
            try:
                self.api.send_dm(who, line, {"kind": "build_room", "host": self.host})
                told = True
            except (
                HUB_AWAY
            ) as e:  # one that is gone must not keep it from the others, nor send it to them twice
                self.log("build_room_untold", to=who, error=str(e)[:120])
        if not told:  # the hub is away: nobody has heard it, so the next look says it
            return
        said.write_text(json.dumps({"at": now}))
        self.log("build_room", free=left)

    def check_scratch(self, now: float) -> None:
        """SCRATCH-SWEEP: one DM a day while a scratchpad on this machine stays over its cap after the sweep, and at once for another
        scratchpad (say_once; scripts/disk_sweep.py
        writes scratch_over.json; its absence means all is within the cap)."""
        file = self.reg.base / "scratch_alert.json"
        try:
            over = json.loads((self.reg.base / "scratch_over.json").read_text())["over"]
        except (OSError, ValueError, KeyError, TypeError):
            over = {}
        had = _record(file)
        if "at" in had:  # written before there was a record per scratchpad
            had = dict.fromkeys(over, had)
        looks = {p: say_once.bad(had.get(p), now, remind=DISK_REPEAT_S) for p in over}
        gone = {
            p: say_once.good(r, now, clear=False).record for p, r in had.items() if p not in over
        }
        kept = {p: r for p, r in gone.items() if r and now - r["at"] < DISK_REPEAT_S}
        if not any(s.tell for s in looks.values()):
            _keep(file, had, kept | {p: s.record for p, s in looks.items()})
            return
        worst = sorted(over.items(), key=lambda kv: -float(kv[1].get("bytes", 0)))[:3]
        parts = "; ".join(
            f"{Path(p).parent.name[:8]} {float(v.get('bytes', 0)) / 2**30:.1f} GiB"
            for p, v in worst
        )
        line = f"{len(over)} scratchpad(s) on {self.host} stay over their {float(worst[0][1].get('cap', 0)) / 2**30:.0f} GiB cap after the sweep (open or fresh files): {parts}."  # fmt: skip
        self.api.send_dm("ayman", line, {"kind": "scratch_over", "host": self.host})
        _keep(
            file, had, kept | {p: say_once.bad({}, now).record for p in over}
        )  # it names them all
        self.log("scratch_over", count=len(over))

    def check_signins(
        self, now: float, read: Callable[[str], signins.Status | None] | None = None
    ) -> None:
        """SIGNIN-WARN: tell Ayman before a Claude login on this machine ends, and when an account is signed out."""
        look = read or (lambda label: signins.read(label, self.launcher.claude))

        def seen(label: str) -> signins.Status | None:
            status = look(label)
            if watch := getattr(self, "signin_watch", None):  # a renewal made by hand counts too
                watch.ledger.see(label, status, datetime.fromtimestamp(now, UTC))
            return status

        def send(line: str, data: dict[str, Any]) -> None:
            self.say_accounts()  # first: Home's row with the button is there before the message
            self.api.send_dm("ayman", line, data)

        said = signins.check(
            self.reg.base / "signin_alert.json",
            self.host,
            datetime.fromtimestamp(now, UTC),
            send,
            seen,
            names=self.account_names,
            log=self.log,
        )
        for label in said:
            self.log("signin_warned", account=label)

    _tailkey_seen: str | None = None  # what the last look found: logged when it changes

    def check_tailnet_key(
        self, now: float, read: Callable[[], datetime | None] | None = None
    ) -> None:
        """TAILKEY-WARN: tell Ayman before this machine's Tailscale key ends."""
        ends = (read or tailnet_key.read)()
        # the first warning may be months off: the log shows from the first look whether the date can be read at all
        seen = ends.isoformat() if ends else "unreadable"
        if seen != self._tailkey_seen:
            self._tailkey_seen = seen
            left = int((ends.timestamp() - now) // 86400) if ends else None
            self.log("tailnet_key", readable=ends is not None, days_left=left)
        if tailnet_key.check(
            self.reg.base / "tailkey_alert.json",
            self.host,
            datetime.fromtimestamp(now, UTC),
            lambda line, data: self.api.send_dm("ayman", line, data),
            lambda: ends,
        ):
            self.log("tailnet_key_warned")

    def start_disk_watch(self, every: float = DISK_EVERY_S) -> threading.Thread:
        """Its own thread: measuring the cause can take minutes and must delay nothing else."""

        def loop() -> None:
            while True:
                clean = True
                try:
                    self.check_tailnet_key(self.clock())
                except Exception as e:  # noqa: BLE001  tried again next time
                    clean = clean and hub_away(e)
                    self.log(
                        "tailnet_key_check_failed", error=f"{type(e).__name__}: {str(e)[:120]}"
                    )
                try:
                    self.check_disk(self.clock())
                    self.check_build_room(self.clock())
                    self.check_scratch(self.clock())
                except Exception as e:  # noqa: BLE001  tried again next time
                    clean = clean and hub_away(e)
                    self.log("disk_check_failed", error=f"{type(e).__name__}: {str(e)[:120]}")
                try:
                    self.check_signins(self.clock())
                except Exception as e:  # noqa: BLE001  tried again next time
                    clean = clean and hub_away(e)
                    self.log("signin_check_failed", error=f"{type(e).__name__}: {str(e)[:120]}")
                if clean:
                    beats.beat(SERVICE, "disk")
                time.sleep(every)

        t = threading.Thread(target=loop, daemon=True, name="disk-watch")
        t.start()
        return t

    def _owners(self) -> dict[str, str]:
        owners: dict[str, str] = {}
        for slug in self.reg.slugs():
            loaded = self.reg.load(slug)
            if loaded is not None:
                owners.update({m.agent_id: slug for m in loaded[0].members})
        return owners

    def sweep_orphans(self) -> list[guard.Orphan]:
        """RUNAWAY-GUARD A: end what a member's command left running (orphaned, and provably the member's)."""
        if os.environ.get("HUB_GUARD_ORPHANS", "1") == "0":
            return []
        return self.reaper.sweep(self._owners(), self.clock())

    def guard_cycle(self) -> None:
        """RUNAWAY-GUARD A + B + C, one `ps` read: reap orphans, hold each team to its share of the cores, watch the machine's load."""
        now, owners = self.clock(), self._owners()
        procs = guard.read_procs()
        if os.environ.get("HUB_GUARD_HEADLESS", "1") != "0":
            # needs no owner: orphaned + headless + temp profile + no client
            self.reaper.sweep_headless(now, procs)
        if os.environ.get("HUB_GUARD_ORPHANS", "1") != "0":
            self.reaper.sweep(owners, now, procs)
        elif owners and procs:
            self.reaper.learn(procs, self.reaper._read_tags(procs, now), owners, now)  # noqa: SLF001
        if not procs or not owners:
            return
        cpu = budget.read_cpu()
        owned = self.reaper.owned(procs, owners, now)
        by_pid = {p.pid: p for p in procs}
        used: dict[str, float] = {}
        for pid, agent in owned.items():
            used[owners[agent]] = used.get(owners[agent], 0.0) + cpu.get(pid, 0.0)
        running = [t for t in used if self.reg.status(t) == "running"]
        cores = os.cpu_count() or 1
        share = budget.team_share(
            cores, len(running), float(os.environ.get("HUB_TEAM_CORES", "0") or 0)
        )
        for team, act in self.budget.step(now, {t: used[t] for t in running}, share):
            pids = [
                pid
                for pid, agent in owned.items()
                if owners[agent] == team and not guard.kept(by_pid[pid].command)
            ]
            if act == "renice":
                done = budget.renice(pids)
                self.log(
                    "team_reniced",
                    team=team,
                    cores=round(used[team], 1),
                    share=round(share, 1),
                    pids=len(done),
                )
            else:
                loaded = self.reg.load(team)
                if loaded and loaded[0].adopted:
                    # only observed: never paused from here (its processes are reniced above)
                    self.log(
                        "team_over_share",
                        team=team,
                        cores=round(used[team], 1),
                        share=round(share, 1),
                    )
                elif loaded and loaded[1] == "running":
                    reason = f"CPU budget: {used[team]:.1f} cores for {int(budget.PAUSE_AFTER_S // 60)}+ min (share {share:.1f} of {cores})"
                    self.pause_team(loaded[0], reason, now + budget.PAUSE_FOR_S)
                    self.log("team_paused_budget", team=team, reason=reason)
        self._load_watch(now, cores, procs, cpu, owned, owners)

    def _load_watch(
        self,
        now: float,
        cores: int,
        procs: list[guard.Proc],
        cpu: dict[int, float],
        owned: dict[int, str],
        owners: dict[str, str],
    ) -> None:
        try:
            load1 = os.getloadavg()[0]
        except OSError:
            return
        if not self.loadwatch.observe(now, load1, cores):
            if self.loadwatch.since is None:
                self.alert = None
            return
        hogs = []
        for pid, c in sorted(cpu.items(), key=lambda kv: -kv[1])[: budget.TOP_N]:
            p = next((x for x in procs if x.pid == pid), None)
            if p is None or c < 0.5:
                continue
            agent = owned.get(pid)
            hogs.append(
                {
                    "owner": f"{owners[agent]}/{agent}" if agent else "",
                    "name": (os.path.basename(p.command.split()[0]) if p.command.split() else "?")[
                        :30
                    ]
                    + (f": {' '.join(p.command.split()[1:4])[:40]}" if agent else ""),
                    "pct": int(c * 100),
                }
            )
        text = budget.alert_text(load1, cores, int(budget.LOAD_FOR_S // 60), hogs)
        if self.alert is None:
            self.log("load_high", host=self.host, text=text)
        self.alert = {"text": text, "hogs": hogs}

    def guard_metrics(self) -> dict[str, Any]:
        """What the machine report carries for the hub: the overload alert and the supervisor's own memory alert (nothing when fine)."""
        out: dict[str, Any] = (
            {"alert": self.alert["text"], "hogs": self.alert["hogs"][: budget.TOP_N]}
            if self.alert
            else {}
        )
        watch = getattr(
            self, "mem_watch", None
        )  # SUPERVISOR-MEM (a supervisor built without __init__ has none)
        if watch is not None and watch.alert:
            out["alert"] = f"{out['alert']} {watch.alert}" if "alert" in out else watch.alert
        return out

    def queue_metrics(self) -> dict[str, Any]:
        """JOBS-LEASE: the oldest job waiting in this host's agent-job queue, once it has waited long enough to matter."""
        try:
            wait = jobs.oldest_wait()
        except Exception as e:  # noqa: BLE001  the report goes without it
            self.log("queue_wait_unread", error=type(e).__name__)
            return {}
        return {"queue": wait} if wait and wait["waited_s"] >= QUEUE_REPORT_S else {}

    def watch_self(self, began: float, rss: Callable[[], float] = selfwatch.rss_mb) -> bool:
        """SUPERVISOR-MEM: record this pass (rss_mb, ms) in the log, keep the memory alert, and say True when the hard limit has held
        for too long and the process must exit (launchd restarts it)."""
        ms = (time.monotonic() - began) * 1000.0
        mb = rss()
        had = self.mem_watch.alert
        action = self.mem_watch.observe(mb, ms)
        self.log("pass", rss_mb=round(mb), ms=round(ms))
        if self.mem_watch.alert and not had:
            self.log(
                "supervisor_mem_high", rss_mb=round(mb), limit_mb=round(self.mem_watch.soft_mb)
            )
        if action == "restart":
            self.log(
                "supervisor_restart_rss", rss_mb=round(mb), limit_mb=round(self.mem_watch.hard_mb)
            )
            return True
        return False

    def start_guard_watch(self, every: float = guard.SWEEP_EVERY_S) -> threading.Thread:
        """Its own thread: a slow `ps` must delay nothing else."""

        def loop() -> None:
            while True:
                try:
                    self.guard_cycle()
                    beats.beat(SERVICE, "guard")
                except Exception as e:  # noqa: BLE001  tried again next time
                    if hub_away(e):
                        beats.beat(SERVICE, "guard")
                    self.log("guard_sweep_failed", error=f"{type(e).__name__}: {str(e)[:120]}")
                time.sleep(every)

        t = threading.Thread(target=loop, daemon=True, name="guard-watch")
        t.start()
        return t

    # ------------------------------------------------------------------ the per-team loop
    def server_of(self, session: str) -> str:
        """The name of the tmux server that session runs in ("" = the default one)."""
        label = getattr(self.t, "label", None)
        return label(session) if label else ""

    def _server_names(self) -> list[str]:
        """The default server and every team's own."""
        labels = getattr(self.t, "labels", None)
        return ["", *sorted(set(labels().values()))] if labels else [""]

    def _server_note(self, name: str) -> Path:
        return self.reg.base / (f"tmux-server-{name}.json" if name else SERVER_NOTE)

    def note_server(self) -> None:
        """F9: which process each tmux server is, written down while it answers: its pid AND start time, never a name."""
        ask = getattr(self.t, "server", None)
        if ask is None:
            return
        for name in self._server_names():
            if not (there := ask(name) if name else ask()):
                continue
            pid, sock = there
            if info := jobs.proc_info(pid):
                seen = json.dumps({"pid": pid, "start": info[0], "socket": sock})
                note = self._server_note(name)
                if not note.is_file() or note.read_text() != seen:
                    note.write_text(seen)

    def socket_gone(self) -> dict[str, int]:
        """The tmux servers that run while their socket file is gone, as {name: pid}. Their members would look dead and be
        started a second time in a second server, so while it is so those teams are not looked at, and nothing is taken up or
        woken. Only files and the process table are read: cheap enough to ask every second."""
        lost: dict[str, int] = {}
        if getattr(self, "reg", None) is None:
            return lost  # a supervisor put together without one (tests of the loop alone) has no server written down
        for name in self._server_names():
            try:
                last = json.loads(self._server_note(name).read_text())
                pid, start, sock = int(last["pid"]), float(last["start"]), str(last["socket"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if pid <= 1 or os.path.exists(sock):
                continue
            info = jobs.proc_info(pid)
            if info is None or info[1] or abs(info[0] - start) > 1:
                continue  # the server is gone (or the pid is another's by now): its members are dead for real
            lost[name] = pid
        return lost

    def _lost_socket(self, name: str, pid: int, now: float) -> None:
        """One event: one line in the log, and one message to the lead of each team on that server with the command that
        repairs it. With the repair switched on (`HUB_TMUX_REPAIR=on` in this process's environment, or the file
        `tmux-repair.on` in the state folder) the server is asked to make the file again (SIGUSR1, tmux's own way) and the
        leads hear only if that did not help for a minute."""
        on = os.environ.get("HUB_TMUX_REPAIR") == "on" or (self.reg.base / REPAIR_SWITCH).exists()
        event = self._socket_lost.get(name)
        if event is None or event["pid"] != pid:
            event = self._socket_lost[name] = {
                "pid": pid,
                "since": now,
                "asked": 0.0,
                "told": set(),
            }
            did = "asked for it again" if on else "would ask for it again"
            self.log("tmux_socket_gone", pid=pid, did=did, **({"server": name} if name else {}))
        if on and now - event["asked"] >= SOCKET_ASK_S:
            event["asked"] = now
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGUSR1)
        if now - event["since"] < (SOCKET_SAY_ON_S if on else SOCKET_SAY_S):
            return  # a server that is just ending looks the same for a moment
        tried = "It was asked to make the file again and has not. " if on else ""
        whose = (
            f"team {name.removeprefix('team-')} is"
            if name
            else "every team on the default server is"
        )
        text = (
            f"tmux on {self.host}: the socket file of a running server is gone, so {whose} not looked after until it is "
            f"back, and no start, stop or change from the console is taken up on this host. {tried}This one command on "
            f"{self.host} brings it back: kill -USR1 {pid}. Please tell Ayman."
        )
        for slug in self.reg.slugs():
            loaded = self.reg.load(slug)
            if loaded is None or loaded[1] not in ("running", "paused"):
                continue
            if self.server_of(loaded[0].tmux_session) != name:
                continue
            lead = loaded[0].lead.agent_id
            if lead in event["told"]:
                continue
            try:
                self.api.send_dm(lead, text, {"kind": "tmux_socket_gone", "host": self.host})
            except HUB_AWAY:
                continue  # said again at the next pass, until it was sent
            event["told"].add(lead)

    def _say_if_servers_damaged(self) -> None:
        """Which team is in which tmux server is read from the last good copy: said once for each time it happens."""
        damaged = getattr(self.t, "damaged", False)
        if damaged and not self.__dict__.get("_servers_said"):
            self.log("servers_file_damaged", file=str(getattr(self.t, "servers", "")))
        self._servers_said = damaged

    def tick(self) -> None:
        lost = self.socket_gone()  # first: a run taken up now would start a second tmux server
        self._lost_now = lost
        self._socket_lost = {n: e for n, e in self._socket_lost.items() if n in lost}
        for name, pid in lost.items():
            self._lost_socket(name, pid, self.clock())
        self._say_if_servers_damaged()
        self.note_server()
        try:
            if not lost:
                self.handle_runs()
        except Exception as e:
            if not hub_away(e):
                raise
            # what the hub asked for waits for it; the teams of this host are looked after all the same
            self.log("runs_skipped", error=f"{type(e).__name__}: {str(e)[:120]}")
        now, worked, failed = self.clock(), 0, 0
        for slug in self.reg.slugs():
            loaded = self.reg.load(slug)
            if loaded is None:
                self.log("registry_unreadable", team=slug)
                continue
            spec, status = loaded
            if self.unseen(spec):
                continue  # its members cannot be seen, and would look dead
            try:
                self._say_if_damaged(spec)
                if status in ("running", "paused"):
                    self.supervise(spec, status, policies.read_usage(self._usage_file(spec)), now)
                if status == "stopped":
                    self._report(spec, now, status)
                self.check_record(spec, now)
            except Exception as e:  # noqa: BLE001  one team's failure must not stop the others
                failed += not hub_away(e)
                self.log("team_error", team=slug, error=f"{type(e).__name__}: {str(e)[:120]}")
            else:
                worked += 1
            if worked:  # also between two teams: a pass with many restarts in it takes long
                beats.beat(SERVICE, "main")
        try:
            self.check_small_ones(now)
        except Exception as e:  # noqa: BLE001  it is asked again in five minutes, and holds nobody up
            self.log("small_ones_failed", error=f"{type(e).__name__}: {str(e)[:120]}")
        if worked or not failed:  # a pass that came to its end, unless every team in it failed
            beats.beat(SERVICE, "main")

    def check_small_ones(self, now: float) -> None:
        """Small changes that are live without a full check and whose ship is gone: one line to the lead (small_ones.py)."""
        if now - self._small_ones_asked < small_ones.EVERY_S:
            return
        self._small_ones_asked = now
        loaded = [self.reg.load(slug) for slug in self.reg.slugs()]
        running = [spec for spec, status in filter(None, loaded) if status in ("running", "paused")]
        for lead in small_ones.tell(
            running,
            now,
            lambda to, line: self.api.send_dm(to, line, {"kind": "small_ones_unchecked"}),
        ):
            self.log("small_ones_unchecked", told=lead)

    def _say_if_damaged(self, spec: TeamSpec) -> None:
        """The team's record is read from its last good copy: its lead is told, once for each time it happens."""
        told = self.__dict__.setdefault("_damage_told", set())
        if spec.slug not in self.reg.damaged:
            told.discard(spec.slug)
        elif spec.slug not in told:
            self.log("registry_damaged", team=spec.slug)
            try:
                self.api.send_dm(
                    spec.lead.agent_id,
                    f"The supervisor's record of team {spec.slug} on {self.host} cannot be read. It goes on with the last good "
                    "copy. Please tell Ayman.",
                    {},
                )
            except HUB_AWAY:
                return  # asked again next time
            told.add(spec.slug)  # only once it was sent

    def _hosted_paused(self, spec: TeamSpec) -> set[str]:
        """Adopted team: the members under a usage pause (only ever the ones the host runs)."""
        if not self.reg.memory(spec.slug).get("hosted_paused"):
            return set()
        return {m.agent_id for m in spec.members if m.managed}

    def pause_hosted(self, spec: TeamSpec, usage: policies.Usage | None, now: float) -> None:
        """Usage pause for the members added from the console to an adopted team: the same decision and pause gate as a managed
        team. The team's own members have their own profile: no gate of ours reads this file and nothing is typed to them."""
        hosted = [m for m in spec.members if m.managed]
        path = spec.team_dir / "PAUSE"
        mem = self.reg.memory(spec.slug)
        paused = mem.get("hosted_paused")
        if not hosted:
            if paused:
                path.unlink(missing_ok=True)
                mem.pop("hosted_paused", None)
                self.reg.save_memory(spec.slug, mem)
            return
        act = policies.usage_decision(usage, spec.policies, paused, now)
        if act.kind == "pause":
            record = {"reason": act.reason, "resume_at": act.resume_at, "at": now}
            path.write_text(json.dumps({**record, "paused_at": now}))
            mem["hosted_paused"] = record
            text = PAUSE_TEXT
        elif act.kind == "resume":
            path.unlink(missing_ok=True)
            mem.pop("hosted_paused", None)
            text = RESUME_TEXT
        else:
            return
        self.reg.save_memory(spec.slug, mem)
        for m in hosted:
            if self.launcher.member_alive(spec, m) and (
                act.kind == "resume" or not self._idle(spec, m, 1)
            ):
                self._tell(spec, m, text, busy_ok=True)
        self.log(f"hosted_{act.kind}", team=spec.slug, reason=act.reason)

    def refresh_bin(self, spec: TeamSpec) -> None:
        """Once per supervisor start (every deploy restarts it), bring EVERY team's `.agent-team/bin` (agent-job, the message hook, the
        gates, hub-card) up to this code. Before, only adopted teams were refreshed: a console-made team kept the copies it was launched
        with, so no later fix to agent-job or the hook ever reached it (ULM ran Dec 1 copies on Dec 2). Unchanged files are not rewritten."""
        if spec.slug in self._bin_fresh or not spec.team_dir.is_dir():
            return
        self._bin_fresh.add(
            spec.slug
        )  # once per start, also on failure: a bin problem must never cost the team its supervision
        try:
            launcher.install_bin(spec)
        except OSError as e:
            self.log("bin_refresh_failed", team=spec.slug, error=str(e)[:200])
        else:
            self.log("bin_refreshed", team=spec.slug)
        self.refresh_charter(spec)  # a bin that cannot be refreshed does not hold back the rules

    def refresh_hooks(self, spec: TeamSpec) -> None:
        """Team provisioning never installed the pipeline git hooks into a team's repository (only a member window opened afterwards
        did, so a team whose windows were already open, or made before the hooks existed, never got them: ULM's commits bound no
        card). Once per supervisor start, for EVERY team, once the hub says the pipeline is on: install what is behind. The commit
        gate stays as the hub's setting has it (observe until switched), so nothing is refused here; binding is active. A hook that is
        not ours is left alone and logged. Never costs the team its supervision."""
        if spec.slug in self._hooks_fresh or not self.launcher.pipeline_truth:
            return
        self._hooks_fresh.add(spec.slug)
        if launcher.hooks_in_working_tree(Path(spec.home_dir)) and launcher.git_hooks_behind(
            Path(spec.home_dir)
        ):
            self.log(
                "git_hooks_skipped",
                team=spec.slug,
                why="its hooks folder is inside the working tree (core.hooksPath)",
            )
            return
        try:
            behind = launcher.install_git_hooks(Path(spec.home_dir))
            left = launcher.git_hooks_behind(Path(spec.home_dir)) if behind else []
        except OSError as e:
            self.log("git_hooks_failed", team=spec.slug, error=str(e)[:200])
            return
        if behind:
            self.log("git_hooks_installed", team=spec.slug, hooks=behind, still_behind=left)

    def refresh_charter(self, spec: TeamSpec) -> None:
        """TEAM-WORKFLOW: once per supervisor start, regenerate every team's rule files (TEAM.md, ROLE, ADOPTED.md, the managed
        CLAUDE.md block, a missing OWNER-BRIEF.md; never directives.json or hierarchy.json) so a rule added to the template reaches teams that already exist. Idempotent: nothing
        changed, nothing rewritten; a failure is logged and never costs the team its supervision."""
        try:
            changed = charter.refresh_rules(spec)
        except (OSError, ValueError) as e:
            self.log("charter_refresh_failed", team=spec.slug, error=str(e)[:200])
            return
        if changed:
            self.log("charter_refreshed", team=spec.slug, files=changed[:12])

    def _unpause_adopted(self, spec: TeamSpec) -> None:
        """An adopted team is only observed: no command pauses or resumes it, and none of the host's ways out of a pause is taken
        for it. A pause the host recorded all the same (the CPU budget did, and it stayed for days) is taken back. Nothing is typed
        into its windows, and a line about the pause that is still owed to one is dropped."""
        mem = self.reg.memory(spec.slug)
        was = mem.pop("paused", None) or {}
        self.reg.save_memory(spec.slug, mem)
        flag = spec.team_dir / "PAUSE"
        try:
            ours = was and json.loads(flag.read_text()).get("reason") == was.get("reason")
        except (OSError, ValueError, AttributeError):
            ours = False
        if ours:
            flag.unlink(missing_ok=True)
        for m in spec.members:
            owed = self._owed(spec, m)
            try:
                if owed.read_text() == PAUSE_TEXT:
                    owed.unlink()
            except OSError:
                pass
        self.reg.set_status(spec.slug, "running")
        self.log("adopted_unpaused", team=spec.slug, reason=str(was.get("reason") or "")[:120])

    def check_record(self, spec: TeamSpec, now: float) -> None:
        """The host's record of this team against the hub's. A pause of the host's own with a time to end is no difference (the hub
        is told why, its status stays). Any other that stays for RECORD_SAY_S is said once to the lead; nothing is started, stopped
        or resumed from here, since either side may be the one a person asked for."""
        ask = getattr(self.api, "team_status", None)  # a hub client without it: nothing to compare
        if ask is None or now - self._record_asked.get(spec.slug, -RECORD_EVERY_S) < RECORD_EVERY_S:
            return
        self._record_asked[spec.slug] = now
        ours = self.reg.status(spec.slug)
        try:
            theirs = ask(spec.slug)
        except HUB_AWAY:
            return  # know nothing: the count goes on from where it was
        held = (self.reg.memory(spec.slug).get("paused") or {}) if ours == "paused" else {}
        if (
            ours not in TEAM_STATES
            or theirs not in TEAM_STATES
            or ours == theirs
            # its lead's pause_team is written on the hub only, by design: the host never pauses an adopted team
            or (spec.adopted and theirs == "paused")
            or float(held.get("resume_at") or 0) > now
        ):
            self._record_differs.pop(spec.slug, None)
            return
        since, said = self._record_differs.get(spec.slug, (now, False))
        self._record_differs[spec.slug] = (since, said)
        if said or now - since < RECORD_SAY_S:
            return
        text = (
            f"Team {spec.slug}: {self.host} has it as {ours}, the hub as {theirs}, for {int((now - since) // 60)} minutes. "
            f"While {self.host} has it as {ours}, it is looked after as {ours}. Pause or resume it in the console to set both."
        )
        try:
            self.api.send_dm(
                spec.lead.agent_id, text, {"kind": "team_record_differs", "team_id": spec.slug}
            )
        except HUB_AWAY:
            return  # said at the next pass
        self._record_differs[spec.slug] = (since, True)
        self.log("team_record_differs", team=spec.slug, here=ours, hub=theirs)

    def brain_rights(self, spec: TeamSpec, status: str) -> TeamSpec:
        """The saved team follows the hub on who may read the Brain; the files of a member that differs are written again (its
        session takes them at its next start). Nothing changes until the hub has said."""
        may = self._brain_said.get(spec.slug)
        changed = (
            []
            if may is None
            else [m.agent_id for m in spec.members if m.brain != (m.agent_id in may)]
        )
        if not changed or not spec.team_dir.is_dir():
            return spec
        members = tuple(replace(m, brain=m.agent_id in (may or ())) for m in spec.members)
        spec = replace(spec, members=members)
        for m in spec.members:
            if m.agent_id in changed:
                self.launcher.write_files(spec, m)
        self.reg.save(spec, status)  # after the files: a write that failed is tried again
        self.log("brain_rights_written", team=spec.slug, members=changed)
        return spec

    def supervise(
        self, spec: TeamSpec, status: str, usage: policies.Usage | None, now: float
    ) -> None:
        spec = self.brain_rights(spec, status)
        self.refresh_bin(spec)
        self.refresh_hooks(spec)
        if spec.adopted and status == "paused":
            self._unpause_adopted(spec)
            status = "running"
        if status in ("running", "paused"):
            self._retry_owed(spec)
        if spec.adopted:
            if status == "running":
                self.restore_adopted(spec, now)
                self.pause_hosted(spec, usage, now)
            self.check_identity(spec, status, now)
            self.check_dialogs(spec, now)
            self.observe(spec, status, now)
            if status == "running" and not self._held(spec):
                self.compact_adopted(spec, now)
            self.ring_doorbells(spec, status, self.reg.memory(spec.slug))
            return
        if self._check_stops(spec):  # an adopted team is never stopped from here
            return
        self.check_identity(spec, status, now)
        self.check_dialogs(spec, now)
        mem = self.reg.memory(spec.slug)
        pol = spec.policies
        # hard stop
        if status == "running" and policies.past_hard_stop(pol.hard_stop, now):
            self.log("hard_stop", team=spec.slug)
            self.stop_team(spec)
            return
        # usage policy
        act = policies.usage_decision(usage, pol, mem.get("paused"), now)
        if act.kind == "pause" and status == "running":
            self.pause_team(spec, act.reason, act.resume_at)
            status = "paused"
            mem = self.reg.memory(spec.slug)
        elif act.kind == "resume" and status == "paused":
            self.resume_team(spec)
            status = "running"
            mem = self.reg.memory(spec.slug)
        # members: crash restarts, compaction, pending model restarts
        facts: list[dict[str, Any]] = []
        compacting_now = any(op.get("phase") for op in mem.get("ops", {}).values())
        self._renew_look(spec, mem, status, now)
        renewing = self._renew_pick(spec, mem, status, now)
        for m in spec.members:
            alive = self.launcher.member_alive(spec, m)
            if not alive:
                # TEAMS-MEMBER-STOP: stopped by hand is not a crash: only Resume (or a team Start) brings it back
                asleep = m.agent_id in mem.get(
                    "asleep", {}
                )  # RM-6: closed on purpose, opened by wake_sleepers
                if m.agent_id in mem.get(
                    "restart_asked", []
                ):  # any later start is the restart that was asked
                    for key in ("restart_at_idle", "restart_asked"):
                        mem[key] = [a for a in mem.get(key, []) if a != m.agent_id]
                if m.agent_id not in mem.get("stopped_members", []) and not asleep:
                    self._restart(spec, m, mem, now)
                facts.append(
                    {"agent_id": m.agent_id, "state": "down", "ctx_pct": None, "at": _iso(now)}
                )
                continue
            if m.agent_id in mem.get("restart_asked", []):
                self._say_if_held(spec, m, mem, status)
            pane = self._pane(spec, m)
            busy, compacting = policies.pane_busy(pane), policies.pane_compacting(pane)
            pct = self._pct(m, pane)
            op = mem.get("ops", {}).get(m.agent_id)
            if op:
                self._advance_op(spec, m, op, mem, pct, busy, now)
            elif (
                m.agent_id in mem.get("restart_at_idle", [])
                and not busy
                and self._may_restart(spec, m, mem, status)
            ):
                self._restart_queued(spec, m, mem)
            elif (
                status == "running" and pct is not None
            ):  # an unknown context is never compacted on a guess
                last = float(mem.get("last_compaction", {}).get(m.agent_id, 0))
                dec = policies.compaction_decision(m, pct, not busy, pol, now, last, compacting_now)
                if dec.kind != "none" and not self._try(spec, m, CHECKPOINT):
                    mem.setdefault("ops", {})[m.agent_id] = {
                        "phase": "checkpoint",
                        "mode": dec.kind,
                        "since": now,
                        "pct": pct,
                        "reason": dec.reason,
                    }
                    compacting_now = True
                    self.log(
                        "compaction_started",
                        team=spec.slug,
                        member=m.agent_id,
                        mode=dec.kind,
                        reason=dec.reason,
                    )
            state = (
                "paused"
                if status == "paused"
                else (
                    "compacting"
                    if compacting or mem.get("ops", {}).get(m.agent_id)
                    else ("busy" if busy else "idle")
                )
            )
            facts.append({"agent_id": m.agent_id, "state": state, "ctx_pct": pct, "at": _iso(now)})
        if renewing:
            self._renew_settle(renewing, mem, now)
        self.reg.save_memory(spec.slug, mem)
        self._report(spec, now, status, facts)
        self.ring_doorbells(spec, status, mem)

    # ------------------------------------------------------------------ crash restart with backoff
    def _restart(
        self, spec: TeamSpec, m: Member, mem: dict[str, Any], now: float, sid: str = ""
    ) -> None:
        times = [t for t in mem.setdefault("restarts", {}).get(m.agent_id, []) if now - t < 600]
        backoff = min(5 * 2 ** max(len(times) - 1, 0), BACKOFF_CAP_S) if times else 0
        if times and now - times[-1] < backoff:
            return
        times.append(now)
        mem["restarts"][m.agent_id] = times
        if (
            len(times) > CRASHLOOP_N
        ):  # a member that keeps dying: say so once per window instead of restarting in silence
            self._crashloop_alert(spec, m, mem, now, len(times))
        if spec.observed(m):
            ok = self.launcher.restore_member(spec, m, sid)
        else:  # the recorded session (it changes at `/clear`), else the one the spec fixes
            sid = identity.restorable_session(
                launcher.member_dir(spec, m), m.session_id, self._transcript
            )
            why = (
                self._session_in_use(spec, m, sid, self.procs(), transcript_too=False)
                if sid
                else ""
            )
            if why:
                self.log("restart_skipped", team=spec.slug, member=m.agent_id, reason=why)
                return
            ok = self.launcher.start_member(spec, replace(m, session_id=sid or m.session_id))
        settled = self.launcher.settle_member(spec, m) if ok else False
        self.log(
            "member_restart",
            team=spec.slug,
            member=m.agent_id,
            crashes_10min=len(times) - 1,
            ok=ok and settled,
        )

    def _crashloop_alert(
        self, spec: TeamSpec, m: Member, mem: dict[str, Any], now: float, crashes: int
    ) -> None:
        """Once, then not for 6 hours, and then with how often it was restarted in the meantime (say_once)."""
        had = mem.setdefault("crashloop_alert", {}).get(m.agent_id)
        said = say_once.bad(had if isinstance(had, dict) else {"at": had}, now, event=True)
        if not said.tell:
            mem["crashloop_alert"][m.agent_id] = said.record
            return
        to = spec.lead.agent_id if m.agent_id != spec.lead.agent_id else "ayman"
        try:
            self.api.send_dm(
                to,
                f"{m.agent_id} ({m.role_title}) has crashed {crashes} times in 10 minutes and is being restarted with backoff. "
                "It shows as down until it stays up; check its window in tmux session "
                + spec.tmux_session
                + "."
                + say_once.often(said, say_once.local(said.since)),
                {"kind": "team_member_crashloop", "team_id": spec.slug, "agent_id": m.agent_id},
            )
            mem["crashloop_alert"][m.agent_id] = said.record
        except HUB_AWAY as e:
            self.log("crashloop_alert_failed", team=spec.slug, member=m.agent_id, error=str(e))
        self.log("member_crashloop", team=spec.slug, member=m.agent_id, crashes_10min=crashes)

    def _free_to_type(self, spec: TeamSpec, m: Member) -> bool:
        """An adopted pane may be someone's chat (Ayman types to the lead): only a waiting one with NOTHING typed, no dialog, and
        still the same a moment later."""
        first = self._pane(spec, m)
        if (
            policies.pane_busy(first)
            or policies.pane_compacting(first)
            or dialogs.showing_dialog(first)
        ):
            return False
        if not identity.input_is_empty(self._styled(spec, m)):
            return False
        time.sleep(DOORBELL_SETTLE_S)
        return self._pane(spec, m) == first and identity.input_is_empty(self._styled(spec, m))

    def compact_adopted(self, spec: TeamSpec, now: float) -> None:
        """COMPACT-ENFORCE: an adopted team is compacted too, at each member's `compact_at_pct` (from the hub), by the managed
        team's own decision and state machine. The team's compaction policy `off` opts it out. Never /clear, never while anything
        is typed, and a member whose context is unknown is left alone."""
        limits = self._compact_at.get(spec.slug) or {}
        if limits and limits != self._net_written.get(spec.slug) and spec.team_dir.is_dir():
            for m in (
                spec.members
            ):  # the native net in each launch script takes effect at that member's next start
                self.launcher.write_files(spec, m)
            self._net_written[spec.slug] = dict(limits)
        mem = self.reg.memory(spec.slug)
        ops = mem.setdefault("ops", {})
        compacting_now = any(op.get("phase") for op in ops.values())
        owed: dict[str, float] = mem.setdefault(
            "resume_owed", {}
        )  # ended its turn for a compaction: still to be told to go on
        for m in spec.members:
            if not self._adopted_alive(spec, m):
                continue
            if m.managed and mem.get("hosted_paused"):
                continue  # under a usage pause: neither compacted nor told to go on until it lifts
            if m.agent_id in owed:
                shown = self._pane(spec, m)
                if policies.pane_busy(shown) and not policies.pane_compacting(shown):
                    owed.pop(m.agent_id)  # someone else set it going
                elif now - owed[m.agent_id] > RESUME_GIVE_UP_S:
                    owed.pop(m.agent_id)
                    self.log("resume_not_typed", team=spec.slug, member=m.agent_id)
                elif self._free_to_type(spec, m) and not self._try(spec, m, RESUME_TEXT):
                    owed.pop(m.agent_id)
                continue
            op = ops.get(m.agent_id)
            limit = limits.get(m.agent_id)
            if not op and not isinstance(limit, int):
                continue
            pane = self._pane(spec, m)
            busy = policies.pane_busy(pane) or policies.pane_compacting(pane)
            pct = self._pct(m, pane, spec)
            if op:
                if now - op.get("since", now) > ADOPTED_OP_MAX_S:
                    ops.pop(m.agent_id)
                    mem.setdefault("last_compaction", {})[m.agent_id] = now
                    owed[m.agent_id] = now
                    continue
                if op["phase"] == "checkpoint" and not self._free_to_type(spec, m):
                    continue
                self._advance_op(spec, m, op, mem, pct, busy, now)
                if m.agent_id not in mem["ops"]:
                    # compacted (or given up): a session that ended its turn for it is told to go on, now or when its pane is free
                    if busy or not self._free_to_type(spec, m) or self._try(spec, m, RESUME_TEXT):
                        owed[m.agent_id] = now
                continue
            assert limit is not None
            if pct is None:
                continue
            pol = replace(
                spec.policies,
                compaction_lead_pct=limit,
                compaction_members_pct=limit,
                compaction_mode="compact",
            )
            last = float(mem.get("last_compaction", {}).get(m.agent_id, 0))
            dec = policies.compaction_decision(m, pct, not busy, pol, now, last, compacting_now)
            if dec.kind == "none" or not self._free_to_type(spec, m):
                continue
            plan = spec.team_dir / f"RESUME_PLAN-{m.agent_id}.md"
            if self._try(spec, m, ADOPTED_CHECKPOINT.replace("{plan}", str(plan))):
                continue
            ops[m.agent_id] = {
                "phase": "checkpoint",
                "mode": dec.kind,
                "since": now,
                "pct": pct,
                "reason": dec.reason,
            }
            compacting_now = True
            self.log(
                "compaction_started",
                team=spec.slug,
                member=m.agent_id,
                mode=dec.kind,
                reason=dec.reason,
            )
        self.reg.save_memory(spec.slug, mem)

    # ------------------------------------------------------------------ compaction state machine (never blocks the loop)
    def _advance_op(
        self,
        spec: TeamSpec,
        m: Member,
        op: dict[str, Any],
        mem: dict[str, Any],
        pct: float | None,
        busy: bool,
        now: float,
    ) -> None:
        plan = spec.team_dir / f"RESUME_PLAN-{m.agent_id}.md"
        if op["phase"] == "checkpoint":
            fresh = plan.exists() and plan.stat().st_mtime >= op["since"] - 1
            if fresh and not busy:
                command = (
                    "/clear"
                    if op["mode"] == "rotate"
                    else f"/compact keep: {m.agent_id} state from RESUME_PLAN, team charter, current task"
                )
                if not self._try(spec, m, command):
                    op.update(phase="compacting", at=now)
            elif now - op["since"] > CHECKPOINT_WAIT_S:
                self.log("checkpoint_timeout", team=spec.slug, member=m.agent_id, mode=op["mode"])
                if op["mode"] == "rotate" or (
                    pct is not None and pct >= policies.HARD_PCT
                ):  # context is nearly full: do it anyway, the hook reloads the charter
                    if not self._try(spec, m, "/clear" if op["mode"] == "rotate" else "/compact"):
                        op.update(phase="compacting", at=now)
                else:
                    mem["ops"].pop(m.agent_id, None)
                    mem.setdefault("last_compaction", {})[m.agent_id] = (
                        now - policies.COOLDOWN_S + 600
                    )  # retry in 10 min
        elif op["phase"] == "compacting":
            if pct is None:  # no reading: the pane going quiet for a minute is the only signal
                done = not busy and now - op["at"] > 60
            else:
                done = pct <= max(op["pct"] - 15, 5) or (
                    not busy and now - op["at"] > 20 and pct < op["pct"] * 0.6
                )
            if done or now - op["at"] > COMPACT_WAIT_S:
                mem["ops"].pop(m.agent_id, None)
                mem.setdefault("last_compaction", {})[m.agent_id] = now
                self.log(
                    "compaction_done",
                    team=spec.slug,
                    member=m.agent_id,
                    before=op["pct"],
                    after=pct,
                    confirmed=done,
                )

    def _blocked_s(self, spec: TeamSpec, agent_id: str) -> int:
        """TASK-214: seconds the member has been inside one foreground tool call (0 unless that is long)."""
        tr = self._member_transcript(spec, agent_id)
        return blocked.blocked_seconds(tr, time.time()) if tr else 0

    def _member_transcript(self, spec: TeamSpec, agent_id: str) -> Path | None:
        m = next((x for x in spec.members if x.agent_id == agent_id), None)
        if m is None:
            return None
        sid = identity.read_record(launcher.member_dir(spec, m)).get("session_id") or m.session_id
        return self._transcript(str(sid)) if sid else None

    def _usage_file(self, spec: TeamSpec) -> Path:
        """The figures of the account the team runs on: a full window of one account never pauses a team on the other."""
        folder = accounts.team_folder(spec.policies.claude_account)
        return self.usage_file if folder is None else folder / self.usage_file.name

    def _usage_reading(self, spec: TeamSpec) -> dict[str, Any] | None:
        """TASK-237: the account's windows as this machine's status line last wrote them, either one alone too. None = nothing to
        say."""
        u = policies.read_usage(self._usage_file(spec))
        if u is None or (u.five_hour_pct is None and u.weekly_pct is None):
            return None
        label = spec.policies.claude_account
        return {
            **({} if label == accounts.MAIN else {"account": label}),
            "five_hour_pct": u.five_hour_pct,
            "five_hour_resets_at": u.five_hour_resets_at,
            "seven_day_pct": u.weekly_pct,
            "seven_day_resets_at": u.weekly_resets_at,
            "captured_at": u.captured_at,
        }

    # ------------------------------------------------------------------ state reports to the hub
    def _report(
        self, spec: TeamSpec, now: float, status: str, facts: list[dict[str, Any]] | None = None
    ) -> None:
        if now - self._last_report.get(spec.slug, 0) < REPORT_EVERY_S:
            return
        self._last_report[spec.slug] = now
        if facts is None:
            facts = [
                {"agent_id": m.agent_id, "state": "down", "ctx_pct": None, "at": _iso(now)}
                for m in spec.members
            ]
        for f in facts:  # the hub accepts only an int 0-100 (or null): a float answers 422 and the team shows `down` (found live, 2026-11-24)
            p = f.get("ctx_pct")
            f["ctx_pct"] = None if p is None else max(0, min(100, int(round(float(p)))))
        pause = None  # TASK-196: tell the hub why and until when a paused team is paused (usage: the reset time); None clears it
        p = self.reg.memory(spec.slug).get("paused") if status == "paused" else None
        if p:
            ra = float(p.get("resume_at") or 0)
            pause = {"reason": str(p.get("reason") or "")[:120], "resume_at": ra or None}
        may_read = {m.agent_id: m for m in spec.members if m.brain}
        answers = functools.cache(launcher.brain_answers)  # one address for all: asked once a pass
        for f in facts:
            if f["state"] != "down" and f["agent_id"] in may_read:
                md = launcher.member_dir(spec, may_read[f["agent_id"]])
                f["brain"] = launcher.brain_state(md, answers)
        events = set(self._events.get(spec.slug, ()))
        usage = self._usage_reading(spec)
        for f in facts:
            if f["state"] != "down":
                f["identity"] = self._ident.get(spec.slug, {}).get(f["agent_id"])
            if f["agent_id"] in events:
                f["identity_relaunched"] = True
            if usage and not spec.adopted:  # TASK-237: members run without the user's status line
                f["usage"] = usage
            if f["state"] == "busy" and (
                n := self._blocked_s(spec, f["agent_id"])
            ):  # idle: a call cut off by a restart
                f["blocked_s"] = n
            if self._refusal_route and f["state"] != "down":  # item 41
                tr = self._member_transcript(spec, f["agent_id"])
                if found := refusals.of(tr, f["state"] == "idle"):
                    f["refusals"] = found
        rings = dict(self._ring_results.get(spec.slug, {}))
        try:
            # the doorbell outcomes ride along only when there are some (an older hub or a test double never sees the key)
            out = (
                self.api.member_state(spec.slug, self.host, facts, pause, rings=rings)
                if rings
                else self.api.member_state(spec.slug, self.host, facts, pause)
            )
            for (
                agent
            ) in rings:  # told: not reported twice (a newer result of the same member stays)
                if self._ring_results.get(spec.slug, {}).get(agent) == rings[agent]:
                    del self._ring_results[spec.slug][agent]
        except HUB_AWAY as e:
            self._live.pop(spec.slug, None)
            self.log("report_failed", team=spec.slug, error=str(e))
            return
        self._events.get(spec.slug, set()).difference_update(events)
        if isinstance(out, dict):
            self.launcher.dev_channel = out.get("team_dev_channel") is True
            self.launcher.pipeline_truth = out.get("pipeline_truth") is True
            self._refusal_route = out.get("refusal_route") is True
            self.launcher.autocompact_pct = int(out.get("team_autocompact_pct") or 0)
            if isinstance(named := out.get("account_names"), dict):
                self.account_names = {str(k): str(v) for k, v in named.items()}
            if isinstance(may := out.get("brain"), list):
                self._brain_said[spec.slug] = {
                    str(a) for a in may
                }  # written by the main loop (brain_rights)
            got = out.get("compact_at")
            limits = (
                {str(a): v for a, v in got.items() if isinstance(v, int)}
                if isinstance(got, dict)
                else {}
            )
            self._compact_at[spec.slug] = limits
            self.launcher.compact_at.update(limits)
            if isinstance(out.get("no_wake"), list) and status == "running":
                self.heal_wakes(spec, out["no_wake"], now)
        if isinstance(orders := out.get("card_folders") if isinstance(out, dict) else None, dict):
            self._folder_orders[spec.slug] = (Path(spec.home_dir), orders)  # done between ticks
        ring = out.get("doorbells") if isinstance(out, dict) else None
        if isinstance(
            ring, list
        ):  # TASK-234: rung by the main loop, never from the heartbeat thread
            self._doorbells.setdefault(spec.slug, set()).update(str(a) for a in ring)
        live = out.get("live") if isinstance(out, dict) else None
        self._live[spec.slug] = live if isinstance(live, dict) else {}


def _span(seconds: float) -> str:
    """How long ago, for a message to a person: this program does not know the zone they read times in."""
    minutes = max(0, int(seconds // 60))
    if minutes < 120:
        return f"{minutes} min"
    return f"{minutes // 60} hours" if minutes < 48 * 60 else f"{minutes // 1440} days"


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int((t % 1) * 1000):03d}Z"


def default_usage_file() -> Path:
    return Path(
        os.environ.get("CLAUDE_USAGE_STATE_FILE")
        or Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()
        / "usage-state.json"
    )
