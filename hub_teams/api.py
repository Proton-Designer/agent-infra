"""The host's view of the hub (docs/80-agent-teams-api.md §7, §11): a small interface the engine codes against, plus the HTTP adapter.

Everything the engine needs is here and nothing else, so tests use an in-memory fake and a contract change touches one file. The
adapter uses the `team-provisioner` identity (tier local, scopes hub:teams + hub:directives + hub:provision, no admin; token in the host Keychain, never given to members) and
only talks to a loopback or https hub (the token travels in a header). Errors are short codes; response bodies are never logged.
"""

from __future__ import annotations

from typing import Any, Protocol
from urllib.parse import quote, urlsplit

import httpx

PROVISIONER_ID = "team-provisioner"


class ApiError(Exception):
    def __init__(self, status: int, code: str = "", message: str = ""):
        super().__init__(f"hub {status} {code}")
        self.status, self.code, self.message = status, code, message


class AgentExists(ApiError):
    pass


class HubApi(Protocol):
    def list_requested_runs(self, host: str) -> list[dict[str, Any]]: ...
    def doorbells(self, host: str) -> list[str]: ...
    def get_spec(self, run_id: str) -> dict[str, Any]: ...
    def claim_run(self, run_id: str, claimed_by: str) -> dict[str, Any]: ...
    def step(self, run_id: str, step: str, state: str, detail: str = "") -> None: ...
    def finish_run(
        self, run_id: str, state: str, team_status: str | None = None, detail: str = ""
    ) -> None: ...
    def create_agent(
        self, agent_id: str, kind: str, scopes: list[str], display_name: str, machine: str
    ) -> str: ...
    def rotate_token(self, agent_id: str) -> str: ...
    def revoke_agent(self, agent_id: str) -> None: ...
    def room_sync(self, team_id: str) -> None: ...
    def member_state(
        self,
        team_id: str,
        host: str,
        members: list[dict[str, Any]],
        pause: dict[str, Any] | None = None,
        rings: dict[str, str] | None = None,
    ) -> dict[str, Any] | None: ...
    def list_directives(self, team_id: str) -> list[dict[str, Any]]: ...
    def team_status(self, team_id: str) -> str: ...
    def job_line(self, host: str) -> dict[str, Any]: ...
    def away_jobs(self, host: str, body: dict[str, Any]) -> dict[str, Any]: ...
    def card_folder(self, team_id: str, card: str, host: str, seen: dict[str, Any]) -> None: ...
    def sleepers(self, host: str) -> list[dict[str, Any]]: ...
    def set_asleep(self, host: str, agent_id: str, asleep: bool) -> None: ...
    def sleep_reasons(self, host: str, agent_id: str) -> list[str]: ...
    def machine_metrics(self, host: str, metrics: dict[str, Any]) -> None: ...
    def pause_order(self, host: str) -> dict[str, Any] | None: ...
    def signins(self, host: str) -> list[dict[str, Any]]: ...
    def signin_state(self, host: str, attempt: str, body: dict[str, Any]) -> None: ...
    def send_dm(self, to_agent: str, text: str, data: dict[str, Any] | None = None) -> None: ...
    def set_member_tmux(
        self, team_id: str, agent_id: str, tmux_target: str, session_id: str
    ) -> None: ...


def check_hub_url(url: str) -> str:
    u = urlsplit(url)
    host = (u.hostname or "").lower()
    if u.scheme == "https" or (u.scheme == "http" and host in ("127.0.0.1", "localhost", "::1")):
        return url.rstrip("/")
    raise ValueError(
        "hub url must be https, or http on a loopback host (the token is sent in a header)"
    )


class HttpHubApi:
    def __init__(
        self, base_url: str, token: str, timeout: float = 15.0, client: httpx.Client | None = None
    ):
        self.base = check_hub_url(base_url)
        self._c = client or httpx.Client(timeout=timeout)
        self._h = {"Authorization": f"Bearer {token}"}

    def _req(
        self, method: str, path: str, body: Any = None, params: dict[str, str] | None = None
    ) -> Any:
        r = self._c.request(method, self.base + path, headers=self._h, json=body, params=params)
        if r.status_code >= 400:
            code, msg = "", ""
            try:
                d = r.json().get("detail")
                if isinstance(d, dict):
                    code, msg = str(d.get("code", "")), str(d.get("message", ""))[:200]
            except (ValueError, AttributeError):
                pass
            raise (AgentExists if (r.status_code == 409 and path == "/v1/agents") else ApiError)(
                r.status_code, code, msg
            )
        if r.status_code == 204 or not r.content:
            return {}
        return r.json()

    def team_status(self, team_id: str) -> str:
        return str(self._req("GET", f"/v1/teams/{quote(team_id, safe='')}").get("status") or "")

    def list_requested_runs(self, host: str) -> list[dict[str, Any]]:
        return self._req(
            "GET", "/v1/provision-runs", params={"state": "requested", "host": host}
        ).get("runs", [])

    def doorbells(self, host: str) -> list[str]:
        """WAKE-IDLE-FAST: members the hub asks this host to ring now."""
        got = self._req("GET", "/v1/doorbells", params={"host": host}).get("doorbells", [])
        return [str(a) for a in got] if isinstance(got, list) else []

    def get_spec(self, run_id: str) -> dict[str, Any]:
        return self._req("GET", f"/v1/provision-runs/{quote(run_id, safe='')}/spec")

    def claim_run(self, run_id: str, claimed_by: str) -> dict[str, Any]:
        return self._req(
            "POST", f"/v1/provision-runs/{quote(run_id, safe='')}/claim", {"claimed_by": claimed_by}
        )

    def step(self, run_id: str, step: str, state: str, detail: str = "") -> None:
        self._req(
            "POST",
            f"/v1/provision-runs/{quote(run_id, safe='')}/steps",
            {"step": step, "state": state, "detail": detail[:500]},
        )

    def finish_run(
        self, run_id: str, state: str, team_status: str | None = None, detail: str = ""
    ) -> None:
        body: dict[str, Any] = {"state": state, "detail": detail[:500]}
        if team_status:
            body["team_status"] = team_status
        self._req("POST", f"/v1/provision-runs/{quote(run_id, safe='')}/finish", body)

    def create_agent(
        self, agent_id: str, kind: str, scopes: list[str], display_name: str, machine: str
    ) -> str:
        d = self._req(
            "POST",
            "/v1/agents",
            {
                "id": agent_id,
                "kind": kind,
                "tier": "local",
                "scopes": scopes,
                "display_name": display_name,
                "machine": machine,
            },
        )
        return str(d["token"])

    def rotate_token(self, agent_id: str) -> str:
        return str(
            self._req("POST", f"/v1/agents/{quote(agent_id, safe='')}/token/rotate")["token"]
        )

    def revoke_agent(self, agent_id: str) -> None:
        """DELETE /v1/agents/{id} (hub:provision: only agents this identity created). 404 = already gone, which the caller treats as done."""
        self._req("DELETE", f"/v1/agents/{quote(agent_id, safe='')}")

    def room_sync(self, team_id: str) -> None:
        self._req("POST", f"/v1/teams/{quote(team_id, safe='')}/room/sync")

    def member_state(
        self,
        team_id: str,
        host: str,
        members: list[dict[str, Any]],
        pause: dict[str, Any] | None = None,
        rings: dict[str, str] | None = None,
    ) -> dict[str, Any] | None:
        body: dict[str, Any] = {"host": host, "members": members, "pause": pause}
        if rings:  # DELIVERY-LOOP C: what became of the doorbells the hub asked for
            body["doorbell_results"] = rings
        return self._req("PUT", f"/v1/teams/{quote(team_id, safe='')}/member-state", body)

    def card_folder(self, team_id: str, card: str, host: str, seen: dict[str, Any]) -> None:
        """Item 44: what this host made, saw or removed for a card."""
        self._req(
            "PUT",
            f"/v1/teams/{quote(team_id, safe='')}/card-folders/{quote(card, safe='')}",
            {"host": host, "seen": seen},
        )

    def sleepers(self, host: str) -> list[dict[str, Any]]:
        """RM-6: the members this host closed to sleep, most urgent first, each with why to open it now (or None)."""
        got = self._req("GET", "/v1/sleepers", params={"host": host}).get("sleepers", [])
        return [s for s in got if isinstance(s, dict)] if isinstance(got, list) else []

    def set_asleep(self, host: str, agent_id: str, asleep: bool) -> None:
        body = {"asleep": asleep, "host": host}
        self._req("PUT", f"/v1/sleepers/{quote(agent_id, safe='')}", body)

    def sleep_reasons(self, host: str, agent_id: str) -> list[str]:
        """What the hub holds against this member sleeping, now. An answer that is not a list of words is itself a reason."""
        got = self._req(
            "GET", f"/v1/sleepers/{quote(agent_id, safe='')}", params={"host": host}
        ).get("reasons")
        return (
            [str(r) for r in got]
            if isinstance(got, list)
            else ["the hub's answer could not be read"]
        )

    def pause_order(self, host: str) -> dict[str, Any] | None:
        got = self._req("GET", f"/v1/machines/{quote(host, safe='')}/pause").get("order")
        return got if isinstance(got, dict) else None

    def machine_metrics(self, host: str, metrics: dict[str, Any]) -> None:
        self._req("PUT", f"/v1/machines/{quote(host, safe='')}/metrics", {"metrics": metrics})

    def signins(self, host: str) -> list[dict[str, Any]]:
        """SIGNIN-FROM-HUB: the sign-ins Ayman has open for this host. A code comes in this answer once and nowhere else."""
        got = self._req("GET", f"/v1/hosts/{quote(host, safe='')}/signins")
        return [a for a in got if isinstance(a, dict)] if isinstance(got, list) else []

    def signin_state(self, host: str, attempt: str, body: dict[str, Any]) -> None:
        self._req(
            "POST", f"/v1/hosts/{quote(host, safe='')}/signins/{quote(attempt, safe='')}", body
        )

    def away_jobs(self, host: str, body: dict[str, Any]) -> dict[str, Any]:
        """AWAY: what waits on this machine for another, and what this one runs for others (hub_teams/away.py)."""
        return self._req("POST", f"/v1/machines/{quote(host, safe='')}/away-jobs", body)

    def job_line(self, host: str) -> dict[str, Any]:
        return self._req("GET", "/v1/job-line", params={"host": host})

    def list_directives(self, team_id: str) -> list[dict[str, Any]]:
        return self._req(
            "GET", "/v1/directives", params={"team": team_id, "status": "active", "limit": "20"}
        ).get("directives", [])

    def send_dm(self, to_agent: str, text: str, data: dict[str, Any] | None = None) -> None:
        self._req(
            "POST",
            f"/v1/dm/{quote(to_agent, safe='')}/messages",
            {"body": text, "data": data or {}},
        )

    def set_member_tmux(
        self, team_id: str, agent_id: str, tmux_target: str, session_id: str
    ) -> None:
        self._req(
            "PATCH",
            f"/v1/teams/{quote(team_id, safe='')}/members/{quote(agent_id, safe='')}",
            {"tmux_target": tmux_target, "session_id": session_id},
        )
