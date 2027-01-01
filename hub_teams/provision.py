"""Provisioning: creating a team for real (docs/80-agent-teams.md §4), as a run of visible steps.

Steps (names from the API contract §7): validate identities charter grounding launch kickoff supervisor. Each step is idempotent, so a
retry (a new run on the same team after a failure) simply runs them again and converges: existing identities are kept, files are
rewritten only when changed, running members are left alone, the kickoff is sent once. Every step is reported to the hub (provision_runs)
as running -> ok | failed; a failure stops the run and the finish call says which step. Detail strings never carry tokens or message text.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hub_teams import accounts, charter, identity, launcher
from hub_teams.api import AgentExists, ApiError, HubApi
from hub_teams.registry import Registry
from hub_teams.secrets import SecretStore
from hub_teams.spec import SpecError, TeamSpec, parse_spec, scopes_for, spec_dict_from_hub

KICKOFF_RING_TRIES, KICKOFF_RING_EVERY_S = 30, 1.5
STEPS = ("validate", "identities", "charter", "grounding", "launch", "kickoff", "supervisor")


OWN_SWITCH = "own-tmux.on"  # F8, in the state folder


class StepFailed(Exception):
    def __init__(self, step: str, detail: str):
        super().__init__(f"{step}: {detail}")
        self.step, self.detail = step, detail


@dataclass
class Outcome:
    ok: bool
    failed_step: str = ""
    detail: str = ""


def kickoff_text(spec: TeamSpec, kickoff_id: str = "") -> str:
    ds = (
        "\n".join(
            f"- {d.get('title', '?')} (done when: {d.get('definition_of_done', '?')}; due {d.get('due_at') or 'no date'})"
            for d in spec.directives
        )
        or "- none yet; `list_directives` shows new ones as they arrive"
    )
    return (
        f"Kickoff for team {spec.name} ({spec.slug}). You are the lead.\n"
        + (
            f"Kickoff id: {kickoff_id}. If you already acted on this kickoff id (your RESUME_PLAN or earlier messages show it), ignore this "
            "message: it is a duplicate.\n"
            if kickoff_id
            else ""
        )
        + "Your charter is in .agent-team/TEAM.md and your role in .agent-team/ROLE-"
        + spec.lead.agent_id
        + ".md (both were loaded at session start).\n"
        f"Active directives:\n{ds}\n\n"
        "Now: build the pipeline. Turn the directives into pipeline tasks (add_pipeline_task), assign them to your team, and keep your "
        "RESUME_PLAN current. Your members are idle until you task them."
    )


def verify_hook(spec: TeamSpec, agent_id: str) -> str:
    """Run the member's SessionStart hook once with a sample payload and check it names the agent: the grounding is proven, not assumed."""
    hook = spec.team_dir / "bin" / "session_start.py"
    env = {
        "AGENT_TEAM_DIR": str(spec.team_dir),
        "AGENT_TEAM_AGENT": agent_id,
        "PATH": "/usr/bin:/bin",
    }
    r = subprocess.run(
        [sys.executable, str(hook)],
        input=json.dumps({"source": "startup"}),
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    if r.returncode != 0:
        raise StepFailed("grounding", f"session hook exited {r.returncode} for {agent_id}")
    try:
        text = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
    except (ValueError, KeyError) as e:
        raise StepFailed("grounding", f"session hook output unreadable for {agent_id}") from e
    if agent_id not in text or "TEAM.md" not in text:
        raise StepFailed("grounding", f"session hook text does not identify {agent_id}")
    return text


class Provisioner:
    def __init__(
        self,
        api: HubApi,
        store: SecretStore,
        team_launcher: launcher.TeamLauncher,
        registry: Registry,
        hub_url: str,
        roots: tuple[Path, ...] | None = None,
        claimer: str = "team-supervisor",
        log: Callable[[str], None] = lambda s: None,
    ):
        self.api, self.store, self.launcher, self.registry = api, store, team_launcher, registry
        self.hub_url, self.roots, self.claimer, self.log = hub_url, roots, claimer, log

    # ---- reporting
    def _step(self, run_id: str, name: str, state: str, detail: str = "") -> None:
        try:
            self.api.step(run_id, name, state, detail)
        except (
            ApiError
        ) as e:  # reporting must not break provisioning; the hub's sweep marks a silent run failed
            self.log(f"step report failed ({name}/{state}): {e}")

    def _run_step(self, run_id: str, name: str, fn: Callable[[], str]) -> None:
        self._step(run_id, name, "running")
        try:
            detail = fn() or ""
        except StepFailed as e:
            self._step(run_id, name, "failed", e.detail)
            raise
        except SpecError as e:
            self._step(run_id, name, "failed", str(e))
            raise StepFailed(name, str(e)) from e
        except ApiError as e:
            d = f"hub {e.status} {e.code}: {e.message}".strip()
            self._step(run_id, name, "failed", d)
            raise StepFailed(name, d) from e
        except Exception as e:  # noqa: BLE001  one clear line, never a traceback or a secret
            d = f"{type(e).__name__}: {str(e)[:200]}"
            self._step(run_id, name, "failed", d)
            raise StepFailed(name, d) from e
        self._step(run_id, name, "ok", detail)

    # ---- the steps
    def _validate(self, payload: dict[str, Any], box: dict[str, Any]) -> str:
        run_id = str((payload.get("run") or {}).get("id") or payload.get("run_id") or "")
        directives: list[dict[str, Any]] = []
        slug = str((payload.get("team") or {}).get("id") or "")
        if slug:
            try:
                directives = self.api.list_directives(slug)
            except ApiError:
                directives = []  # kickoff then says "none yet"; not a reason to stop provisioning
        self.launcher.dev_channel = payload.get("team_dev_channel") is True
        self.launcher.pipeline_truth = payload.get("pipeline_truth") is True
        self.launcher.autocompact_pct = int(payload.get("team_autocompact_pct") or 0)
        d = spec_dict_from_hub(payload, directives)
        d["run_id"] = run_id or d.get("run_id")
        spec = parse_spec(d, self.roots)
        if not spec.adopted and (why := accounts.not_ready(spec.policies.claude_account)):
            raise StepFailed("validate", why)
        if (
            spec.adopted
        ):  # the team's directory is the live repo: it must exist and we never create or mark it
            if not spec.home_dir.is_dir():
                raise StepFailed(
                    "validate", f"adopted team directory {spec.home_dir} does not exist"
                )
            spec.team_dir.mkdir(exist_ok=True)
        elif (
            not spec.home_dir.exists()
        ):  # remember that WE created it: only such a directory may ever be removed by `delete`
            spec.home_dir.mkdir(parents=True)
            spec.team_dir.mkdir(exist_ok=True)
            (spec.team_dir / charter.CREATED_MARKER).write_text(spec.run_id + "\n")
        else:
            spec.home_dir.mkdir(parents=True, exist_ok=True)
        box["spec"] = spec
        return f"{len(spec.members)} members, home {spec.home_dir}"

    def _identities(self, box: dict[str, Any]) -> str:
        spec: TeamSpec = box["spec"]
        made = kept = rotated = 0
        for m in spec.members:
            if spec.adopted and m.existing:
                kept += 1  # an adopted member's identity is never created, rotated or revoked here (the lead keeps its own token and scopes)
                continue
            if self.store.get(m.agent_id):
                kept += 1
                continue
            try:
                tok = self.api.create_agent(
                    m.agent_id,
                    "claude_code",
                    list(scopes_for(m)),
                    f"{m.role_title} ({spec.name})",
                    spec.host,
                )
                made += 1
            except AgentExists:
                tok = self.api.rotate_token(
                    m.agent_id
                )  # the agent exists but this host has no token for it
                rotated += 1
            self.store.set(m.agent_id, tok)
        self.api.room_sync(spec.slug)
        return f"created {made}, kept {kept}, token rotated {rotated}; room synced"

    def _charter(self, box: dict[str, Any]) -> str:
        changed = charter.write_charter(box["spec"])
        return f"{len(changed)} files written" if changed else "unchanged"

    def _grounding(self, box: dict[str, Any]) -> str:
        spec: TeamSpec = box["spec"]
        launcher.install_bin(spec)
        for m in spec.members:
            launcher.write_member_files(
                spec,
                m,
                self.hub_url,
                self.launcher.hub_repo,
                self.launcher.claude,
                self.launcher.token_cmd,
                dev_channel=self.launcher.dev_channel,
                autocompact_pct=self.launcher.autocompact_pct,
            )
            verify_hook(spec, m.agent_id)
        return f"hooks, gates, settings and launch scripts for {len(spec.members)} members; session hook verified"

    def _adopt(self, spec: TeamSpec) -> str:
        """The adopted counterpart of `launch`: prove the existing windows are there and record them; start NOTHING."""
        t = self.launcher.t
        if not t.has_session(spec.tmux_session):
            raise StepFailed("launch", f"tmux session {spec.tmux_session} does not exist")
        have = set(t.windows(spec.tmux_session))
        missing = [m.window for m in spec.members if m.window not in have]
        if missing:
            raise StepFailed(
                "launch", f"no tmux window named {', '.join(missing)} in {spec.tmux_session}"
            )
        for m in spec.members:
            try:
                self.api.set_member_tmux(
                    spec.slug, m.agent_id, f"{spec.tmux_session}:{m.window}", m.session_id
                )
            except ApiError:
                pass
        return f"adopted {len(spec.members)} existing windows in {spec.tmux_session}; nothing was started"

    def _launch(self, box: dict[str, Any]) -> str:
        spec: TeamSpec = box["spec"]
        if spec.adopted:
            return self._adopt(spec)
        self._choose_server(spec)
        res = self.launcher.launch(spec)
        if res.failed:
            raise StepFailed("launch", "did not come up: " + ", ".join(res.failed))
        for m in spec.members:
            try:
                self.api.set_member_tmux(
                    spec.slug, m.agent_id, f"{spec.tmux_session}:{m.window}", m.session_id
                )
            except ApiError:
                pass  # informational for the console; never a reason to fail a launched team
        self.launcher.show_team(spec)
        return f"started {len(res.started)}, already up {len(res.already_up)}"

    def _choose_server(self, spec: TeamSpec) -> None:
        """F8: switched on, a team that is new to this host runs in a tmux server of its own. Decided once: a team that is
        here already, or whose session the default server holds, stays where it is."""
        tmux = self.launcher.t
        choose = getattr(tmux, "own_server", None)
        if (
            choose is None
            or self.registry.load(spec.slug) is not None
            or tmux.label(spec.tmux_session)
        ):
            return
        switched = os.environ.get("HUB_TEAM_OWN_TMUX") == "on"
        on = switched or (self.registry.base / OWN_SWITCH).exists()
        choose(spec.tmux_session, on and not tmux.has_session(spec.tmux_session))

    def _kickoff(self, box: dict[str, Any]) -> str:
        spec: TeamSpec = box["spec"]
        if spec.adopted:
            return "skipped: the adopted lead is already working"
        marker = spec.team_dir / "kickoff.json"
        old: dict[str, Any] = {}
        try:
            old = json.loads(marker.read_text())
        except (OSError, ValueError):
            pass
        if old.get("state") == "sent":
            return "already sent"
        # The marker goes down BEFORE the DM, in state "pending", carrying the kickoff id. A run killed between the two (or after the DM,
        # before "sent") resends with the SAME id, and the lead ignores an id it has already acted on: at-least-once delivery, once in effect.
        kid = str(old.get("id") or spec.run_id or "kickoff")
        marker.write_text(json.dumps({"state": "pending", "id": kid}))
        self.api.send_dm(
            spec.lead.agent_id,
            kickoff_text(spec, kid),
            {
                "kind": "team_kickoff",
                "team_id": spec.slug,
                "kickoff_id": kid,
                "run_id": spec.run_id,
            },
        )
        marker.write_text(json.dumps({"state": "sent", "id": kid}))
        return (
            f"kickoff sent to {spec.lead.agent_id}"
            + (" (resend after an interrupted run)" if old else "")
            + self._ring_lead(spec)
        )

    def _ring_lead(self, spec: TeamSpec) -> str:
        """TEAM-WAKE-FROM-START: a fresh session has had no turn, so nothing of its own will start one: the lead's first turn is
        started here by the fixed doorbell line, only into an empty input box. Not landing never fails the run (the hub rings again)."""
        from hub_teams.supervisor import ring_pane  # (at module level: an import cycle)

        t = getattr(self.launcher, "t", None)
        if t is None:
            return ""

        def box() -> str:
            styled = t.pane_styled(spec.tmux_session, spec.lead.window, 40)
            if styled:
                return identity.without_dim(styled)
            return t.pane(spec.tmux_session, spec.lead.window, 40)

        result = ""
        for _ in range(KICKOFF_RING_TRIES):
            result = ring_pane(t, spec, spec.lead, box)
            if result == "rung":
                return "; its first turn was started"
            self.launcher._sleep_for(KICKOFF_RING_EVERY_S)
        return f"; its pane was not ready ({result}), the hub will ring it"

    def _supervisor(self, box: dict[str, Any]) -> str:
        spec: TeamSpec = box["spec"]
        self.registry.save(spec, "running")
        return "registered with the host supervisor"

    # ---- the run
    def create(self, run_id: str, payload: dict[str, Any]) -> Outcome:
        box: dict[str, Any] = {}
        try:
            self._run_step(run_id, "validate", lambda: self._validate(payload, box))
            for name, fn in (
                ("identities", self._identities),
                ("charter", self._charter),
                ("grounding", self._grounding),
                ("launch", self._launch),
                ("kickoff", self._kickoff),
                ("supervisor", self._supervisor),
            ):
                self._run_step(run_id, name, lambda fn=fn: fn(box))  # type: ignore[misc]
        except StepFailed as e:
            return Outcome(False, e.step, e.detail)
        return Outcome(True)
