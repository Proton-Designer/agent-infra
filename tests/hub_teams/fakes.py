"""An in-memory HubApi (records every call) and helpers to build specs, for tests."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from hub_teams.api import AgentExists, ApiError
from hub_teams.supervisor import TeamSupervisor

NOWHERE = Path("/nonexistent/bare-supervisor")  # a check that writes under it fails loudly


def bare_supervisor(base: Path = NOWHERE) -> Any:
    """A supervisor for a test of one of its checks. `__init__` itself runs, so every field it sets is there at its start value,
    new ones too. No hub, launcher or tmux (a use of one raises), no process is read or signalled and no account of this machine
    is looked at; set on it what the check needs."""

    def no_kill(pid: int, sig: int) -> None:
        raise AssertionError(f"a bare supervisor tried to signal process {pid}")

    none: Any = None
    reg: Any = SimpleNamespace(base=base)
    prov: Any = SimpleNamespace(store=None)
    sup = TeamSupervisor(
        "mini", none, reg, none, prov, none, base / "usage.json", roots=(), procs=lambda: []
    )
    sup.reaper.kill, sup.reaper.procs = no_kill, lambda: []
    sup.signin.report = lambda: []
    return sup


class FakeHub:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.agents: dict[str, list[str]] = {}
        self.dms: list[tuple[str, str, dict]] = []
        self.steps: list[tuple[str, str, str, str]] = []
        self.finished: list[tuple] = []
        self.states: list[tuple[str, str, list]] = []
        self.pauses: list[
            tuple[str, dict | None]
        ] = []  # TASK-196: the pause note sent with each member-state report
        self.requested: list[dict[str, Any]] = []
        self.payloads: dict[str, dict[str, Any]] = {}
        self.fail: dict[str, int] = {}  # method name -> times to fail with a 500
        self.existing: set[str] = set()  # agent ids the hub "already has" (create -> 409)
        self.claimed: set[str] = set()
        self.directives: list[dict[str, Any]] = [
            {"title": "Ship v1", "definition_of_done": "tests green", "due_at": None}
        ]

    def _maybe_fail(self, name: str) -> None:
        if self.fail.get(name, 0) > 0:
            self.fail[name] -= 1
            raise ApiError(500, "boom", "injected failure")

    def team_status(self, team_id: str) -> str:
        return ""  # no record of the team: nothing to compare the host with

    def list_requested_runs(self, host: str):
        return [r for r in self.requested if r["id"] not in self.claimed]

    def doorbells(
        self, host: str
    ) -> list[str]:  # WAKE-IDLE-FAST: nobody asks for a ring unless a test says so
        return []

    def get_spec(self, run_id):
        return self.payloads[run_id]

    def claim_run(self, run_id, claimed_by):
        if run_id in self.claimed:
            raise ApiError(409, "already_claimed")
        self.claimed.add(run_id)
        return {}

    def step(self, run_id, step, state, detail=""):
        self.steps.append((run_id, step, state, detail))

    def finish_run(self, run_id, state, team_status=None, detail=""):
        self.finished.append((run_id, state, team_status, detail))

    def create_agent(self, agent_id, kind, scopes, display_name, machine):
        self._maybe_fail("create_agent")
        if agent_id in self.existing or agent_id in self.agents:
            raise AgentExists(409, "exists")
        self.agents[agent_id] = list(scopes)
        self.calls.append(("create_agent", agent_id))
        return f"tok-{agent_id}"

    def rotate_token(self, agent_id):
        self.calls.append(("rotate", agent_id))
        return f"tok2-{agent_id}"

    def revoke_agent(self, agent_id):
        self._maybe_fail("revoke_agent")
        if agent_id not in self.agents:
            raise ApiError(404, "not_found")
        del self.agents[agent_id]
        self.calls.append(("revoke", agent_id))

    def room_sync(self, team_id):
        self._maybe_fail("room_sync")
        self.calls.append(("room_sync", team_id))

    def member_state(self, team_id, host, members, pause=None, rings=None):
        for m in members:  # the production hub's validation (hub/teams/service.py report_member_state): a float ctx_pct is a 422
            if m.get("state") not in ("idle", "busy", "compacting", "paused", "down"):
                raise ApiError(422, "", "state must be idle|busy|compacting|paused|down")
            pct = m.get("ctx_pct")
            if pct is not None and not (isinstance(pct, int) and 0 <= pct <= 100):
                raise ApiError(422, "", "ctx_pct 0-100")
        self.states.append((team_id, host, members))
        self.pauses.append((team_id, pause))

    def machine_metrics(self, host, metrics):
        self._maybe_fail("machine_metrics")
        self.machines = [*getattr(self, "machines", []), (host, metrics)]

    def pause_order(self, host):
        return None

    def signins(
        self, host: str
    ) -> list[dict[str, Any]]:  # SIGNIN-FROM-HUB: none open unless a test says so
        return []

    def signin_state(self, host: str, attempt: str, body: dict[str, Any]) -> None:
        self.calls.append(("signin_state", attempt, body.get("state")))

    def job_line(self, host):
        return {}

    def card_folder(self, team_id: str, card: str, host: str, seen: dict[str, Any]) -> None:
        return None

    def away_jobs(self, host, body):
        return {}

    def sleepers(self, host):
        self._maybe_fail("sleepers")
        return [
            {"agent": a, "since": "", "wake": getattr(self, "wakes", {}).get(a)}
            for a in sorted(getattr(self, "asleep", set()))
        ]

    def sleep_reasons(self, host, agent_id):
        self._maybe_fail("sleep_reasons")
        return list(getattr(self, "against_sleep", []))

    def set_asleep(self, host, agent_id, asleep):
        self._maybe_fail("set_asleep")
        got = self.asleep = getattr(self, "asleep", set())
        (got.add if asleep else got.discard)(agent_id)

    def list_directives(self, team_id):
        return self.directives

    def send_dm(self, to_agent, text, data=None):
        self._maybe_fail("send_dm")
        self.dms.append((to_agent, text, data or {}))

    def set_member_tmux(self, team_id, agent_id, tmux_target, session_id):
        self.calls.append(("tmux", agent_id, tmux_target))


def hub_payload(
    slug: str,
    home: str,
    run_id: str = "RUN1",
    members: list[dict] | None = None,
    policies: dict | None = None,
    action: str = "create",
) -> dict[str, Any]:
    """The shape of GET /v1/provision-runs/{run}/spec (docs/80-agent-teams-api.md §7)."""
    ms = members or [
        {
            "agent_id": f"{slug}-lead-1",
            "role_title": "Team lead",
            "role_key": "lead",
            "parent_agent_id": None,
            "model": "sonnet",
            "effort": None,
            "position": 0,
        },
        {
            "agent_id": f"{slug}-engineer-1",
            "role_title": "Engineer",
            "role_key": "engineer",
            "parent_agent_id": f"{slug}-lead-1",
            "model": "haiku",
            "effort": "low",
            "position": 1,
        },
    ]
    return {
        "run": {"id": run_id, "action": action, "state": "running"},
        "team": {
            "id": slug,
            "name": f"Team {slug}",
            "purpose": "test the engine",
            "focus": "this week",
            "kind": "claude_code",
            "host": "mini",
            "home_dir": home,
            "policies": policies or {},
        },
        "members": ms,
        "host": "mini",
        "home_dir": home,
        "policies": policies or {},
    }


class RecTmux:
    """A tmux that only answers questions and RECORDS every mutating call (type, key, new/kill window or session)."""

    def __init__(self) -> None:
        self.session = "team-x"
        self.win: dict[str, str] = {}
        self.styled: dict[
            str, str
        ] = {}  # `capture-pane -e` output per window, when a test gives one
        self.mutations: list[tuple[Any, ...]] = []

    def has_session(self, s: str) -> bool:
        return s == self.session

    def windows(self, s: str) -> list[str]:
        return list(self.win) if s == self.session else []

    def pane(self, s: str, w: str, lines: int = 60) -> str:
        return self.win.get(w, "")

    def pane_styled(self, s: str, w: str, lines: int = 40) -> str:
        return self.styled.get(w) or self.win.get(w, "")

    def pane_command(self, s: str, w: str) -> str:
        return "claude"

    def type(self, *a: Any, **_: Any) -> None:
        self.mutations.append(("type", *a))

    def key(self, *a: Any) -> None:
        self.mutations.append(("key", *a))

    def new_window(self, *a: Any) -> bool:
        self.mutations.append(("new_window", *a))
        return True

    def new_session(self, *a: Any) -> bool:
        self.mutations.append(("new_session", *a))
        return True

    def kill_window(self, *a: Any) -> None:
        self.mutations.append(("kill_window", *a))

    def kill_session(self, *a: Any) -> None:
        self.mutations.append(("kill_session", *a))
