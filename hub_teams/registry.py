"""The host registry: which teams this host's supervisor looks after, and their intent (running | paused | stopped).

Plain JSON files under `$TEAMS_STATE_DIR` (default ~/.local/state/agent-teams): `teams/<slug>.json` = {status, spec} and
`supervisor/<slug>.json` = the supervisor's per-team memory (backoff, last compaction, pause record). The hub holds the durable record;
this is what lets a restarted supervisor continue without asking (ADR 0009: state is files, never a transcript)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from hub_teams.spec import SLUG_RE, TeamSpec, parse_spec, spec_to_dict


def state_dir() -> Path:
    d = Path(os.environ.get("TEAMS_STATE_DIR") or "~/.local/state/agent-teams").expanduser()
    for sub in ("teams", "supervisor"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    return d


def _atomic(path: Path, data: Any) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    os.replace(tmp, path)


class Registry:
    def __init__(self, base: Path | None = None, roots: tuple[Path, ...] | None = None):
        self.base = base or state_dir()
        for sub in ("teams", "supervisor"):
            (self.base / sub).mkdir(parents=True, exist_ok=True)
        self.roots = roots

    def _path(self, slug: str, kind: str = "teams") -> Path:
        if not SLUG_RE.fullmatch(slug):
            raise ValueError("bad team slug")
        return self.base / kind / f"{slug}.json"

    def save(self, spec: TeamSpec, status: str) -> None:
        _atomic(self._path(spec.slug), {"status": status, "spec": spec_to_dict(spec)})

    def set_status(self, slug: str, status: str) -> None:
        d = json.loads(self._path(slug).read_text())
        d["status"] = status
        _atomic(self._path(slug), d)

    def status(self, slug: str) -> str | None:
        try:
            return json.loads(self._path(slug).read_text()).get("status")
        except (OSError, ValueError):
            return None

    def load(self, slug: str) -> tuple[TeamSpec, str] | None:
        try:
            d = json.loads(self._path(slug).read_text())
            return parse_spec(d["spec"], self.roots), str(d["status"])
        except (OSError, ValueError, KeyError):
            return None

    def slugs(self) -> list[str]:
        return sorted(p.stem for p in (self.base / "teams").glob("*.json"))

    def remove(self, slug: str) -> None:
        self._path(slug).unlink(missing_ok=True)
        self._path(slug, "supervisor").unlink(missing_ok=True)

    # the supervisor's per-team memory
    def memory(self, slug: str) -> dict[str, Any]:
        try:
            return json.loads(self._path(slug, "supervisor").read_text())
        except (OSError, ValueError):
            return {}

    def save_memory(self, slug: str, mem: dict[str, Any]) -> None:
        _atomic(self._path(slug, "supervisor"), mem)
