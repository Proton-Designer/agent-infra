"""The host registry: which teams this host's supervisor looks after, and their intent (running | paused | stopped).

Plain JSON files under `$TEAMS_STATE_DIR` (default ~/.local/state/agent-teams): `teams/<slug>.json` = {status, spec} and
`supervisor/<slug>.json` = the supervisor's per-team memory (backoff, last compaction, pause record). The hub holds the durable record;
this is what lets a restarted supervisor continue without asking (ADR 0009: state is files, never a transcript)."""

from __future__ import annotations

import contextlib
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
        self.damaged: set[str] = (
            set()
        )  # slugs read from their last good copy, for whoever tells the team's lead

    def _path(self, slug: str, kind: str = "teams") -> Path:
        if not SLUG_RE.fullmatch(slug):
            raise ValueError("bad team slug")
        return self.base / kind / f"{slug}.json"

    def _good(self, slug: str) -> Path:
        return self._path(slug).with_suffix(".json.good")

    def _write(self, slug: str, doc: dict[str, Any]) -> None:
        _atomic(self._path(slug), doc)
        _atomic(self._good(slug), doc)

    def _read(self, slug: str) -> dict[str, Any] | None:
        """The team's file; when it cannot be read, the last one that could (phase 4, F5): a damaged file must not leave a team
        that nobody looks after."""
        try:
            d = json.loads(self._path(slug).read_text())
            if isinstance(d, dict) and {"spec", "status"} <= d.keys():
                self.damaged.discard(slug)
                if (
                    not self._good(slug).exists()
                ):  # a team made before the copies were: it gets one at its first good read
                    with contextlib.suppress(OSError):
                        _atomic(self._good(slug), d)
                return d
        except FileNotFoundError:
            return None  # not there at all: removed, not damaged
        except (OSError, ValueError):
            pass
        try:
            d = json.loads(self._good(slug).read_text())
        except (OSError, ValueError):
            return None
        self.damaged.add(slug)
        return d if isinstance(d, dict) else None

    def save(self, spec: TeamSpec, status: str) -> None:
        self._write(spec.slug, {"status": status, "spec": spec_to_dict(spec)})

    def set_status(self, slug: str, status: str) -> None:
        d = self._read(slug)
        if d is None:
            raise FileNotFoundError(f"no readable record of team {slug}")
        d["status"] = status
        self._write(slug, d)

    def status(self, slug: str) -> str | None:
        d = self._read(slug)
        return None if d is None else d.get("status")

    def load(self, slug: str) -> tuple[TeamSpec, str] | None:
        d = self._read(slug)
        try:
            return None if d is None else (parse_spec(d["spec"], self.roots), str(d["status"]))
        except (ValueError, KeyError):
            return None

    def slugs(self) -> list[str]:
        return sorted(p.stem for p in (self.base / "teams").glob("*.json"))

    def remove(self, slug: str) -> None:
        self._path(slug).unlink(missing_ok=True)
        self._good(slug).unlink(missing_ok=True)
        self._path(slug, "supervisor").unlink(missing_ok=True)

    # the supervisor's per-team memory
    def memory(self, slug: str) -> dict[str, Any]:
        try:
            return json.loads(self._path(slug, "supervisor").read_text())
        except (OSError, ValueError):
            return {}

    def save_memory(self, slug: str, mem: dict[str, Any]) -> None:
        _atomic(self._path(slug, "supervisor"), mem)
