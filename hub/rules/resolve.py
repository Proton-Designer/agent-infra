"""resolve(): what one agent is under, from the default ruleset and the active modes (pure; RULES.md, Model).

* candidates: rules of the default and of every mode whose target covers the agent, whose scope and conditions match;
* the winner is the most specific NON-locked candidate (agent > team_role > role > team > platform > all); at equal specificity a
  mode beats the default and the later activated mode beats the earlier; still equal, the stricter value;
* a locked rule is a floor: the result is never looser than the strictest locked candidate."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from hub.invisible import is_invisible
from hub.rules.catalog import Entry, is_custom

RANK = {"all": 0, "platform": 1, "team": 2, "role": 3, "team_role": 4, "agent": 5}
TEXT_MAX = 6000


@dataclass(frozen=True)
class Agent:
    id: str
    platform: str
    teams: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    machine: str | None = None
    repo: str | None = None
    team_roles: tuple[str, ...] = ()  # "<team_id>:<role_key>", from membership only


@dataclass(frozen=True)
class Rule:
    id: str
    ruleset: str
    scope_kind: str
    scope_id: str
    key: str
    value: Any
    locked: bool = False
    conditions: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Mode:
    ruleset: str
    name: str
    target: str  # "all" | "team:<id>"
    started_at: str
    rules: Sequence[Rule]


def covers(target: str, agent: Agent) -> bool:
    return target == "all" or target.removeprefix("team:") in agent.teams


def matches(
    scope_kind: str,
    scope_id: str,
    conditions: Mapping[str, str],
    agent: Agent,
    locked: bool = False,
) -> bool:
    """Conditions are trusted hints: the repo is what the agent's own hook reports (it could claim another one); the
    machine comes from the agent's row, never from a request. A locked rule fails closed on a fact nobody gave."""
    inside = {
        "all": True,
        "platform": scope_id == agent.platform,
        "team": scope_id in agent.teams,
        "role": scope_id in agent.roles,
        "team_role": scope_id in agent.team_roles,
        "agent": scope_id == agent.id,
    }.get(scope_kind, False)
    facts = {"repo": agent.repo, "machine": agent.machine}
    return inside and all(
        facts.get(k) == v or (locked and not facts.get(k)) for k, v in conditions.items() if v
    )


def strictness(entry: Entry | None, value: Any) -> int:
    """Larger = stricter. Text has no order."""
    if entry is None:
        return 0
    if entry.stricter == "true":
        return int(bool(value))
    if entry.stricter == "lower":
        return -int(value)
    if entry.stricter == "higher":
        return int(value)
    if isinstance(entry.stricter, list):
        return entry.stricter.index(value) if value in entry.stricter else -1
    return 0


def one_line(text: Any) -> str:
    kept = "".join(
        " " if ch.isspace() else ch
        for ch in str(text)
        if ch.isspace() or (unicodedata.category(ch)[0] != "C" and not is_invisible(ch))
    )
    return " ".join(kept.split())


def _sentence(entry: Entry | None, value: Any) -> str:
    if entry is None:
        return one_line(value)
    if entry.value_type == "int":
        return entry.say.format(value=value)
    return entry.say.get(value, f"{entry.title}: {one_line(value)}")


def _source(rule: Rule) -> dict[str, Any]:
    return {
        "ruleset": rule.ruleset,
        "scope_kind": rule.scope_kind,
        "scope_id": rule.scope_id or None,
    }


def resolve(
    agent: Agent,
    default_rules: Iterable[Rule],
    modes: Iterable[Mode],
    catalog: Mapping[str, Entry],
) -> dict[str, Any]:
    """{hash, rules, text}. A key nobody set is absent: not in force."""
    found: dict[str, list[tuple[tuple[Any, ...], Rule]]] = {}
    layers: list[tuple[int, str, Iterable[Rule]]] = [(0, "", default_rules)]
    layers += [(1, m.started_at, m.rules) for m in modes if covers(m.target, agent)]
    for is_mode, started, rules in layers:
        for r in rules:
            if r.key not in catalog and not is_custom(r.key):
                continue
            if not matches(r.scope_kind, r.scope_id, r.conditions, agent, r.locked):
                continue
            entry = catalog.get(r.key)
            order = (RANK[r.scope_kind], is_mode, started, strictness(entry, r.value), r.id)
            found.setdefault(r.key, []).append((order, r))

    out: list[dict[str, Any]] = []
    for key in sorted(found):
        entry = catalog.get(key)
        ranked = [r for _, r in sorted(found[key], key=lambda c: c[0], reverse=True)]
        floors = [r for r in ranked if r.locked]
        floor = max(
            floors, key=lambda r: strictness(entry, r.value), default=None
        )  # first = most specific
        winner = next((r for r in ranked if not r.locked), None)
        if floor is not None and (
            winner is None
            or entry is None  # text has no order: a locked text is simply the text
            or strictness(entry, floor.value) >= strictness(entry, winner.value)
        ):
            winner = floor
        assert winner is not None
        # locks that provably hold for ANY session of this platform: the Default ruleset (a mode comes and goes, and has a
        # target), set for all or for the platform, with no condition. Hooks may apply these to a session they cannot identify.
        anyone = [
            r
            for r in floors
            if r.ruleset == "default" and r.scope_kind in ("all", "platform") and not r.conditions
        ]
        held = max(anyone, key=lambda r: strictness(entry, r.value), default=None)
        out.append(
            {
                "key": key,
                "title": entry.title if entry else key.removeprefix("custom:"),
                "value": winner.value,
                "locked": floor is not None,
                "source": _source(winner),
                "enforcement": entry.enforcement()[agent.platform] if entry else "reminder",
                "overridden": [
                    {"value": r.value, "locked": r.locked, "source": _source(r)}
                    for r in ranked
                    if r is not winner
                ],
                **(
                    {"everyone": {"value": held.value, "scope_kind": held.scope_kind}}
                    if held
                    else {}
                ),
            }
        )

    canonical = json.dumps(
        [[r["key"], r["value"], r["locked"], r["enforcement"], r.get("everyone")] for r in out],
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    return {"hash": digest, "rules": out, "text": render(out, digest, catalog)}


def render(rules: Sequence[Mapping[str, Any]], digest: str, catalog: Mapping[str, Entry]) -> str:
    """The block an agent reads. Built from values only, so it changes exactly when the hash does."""
    if not rules:
        return ""
    head = (
        f"Owner's standing rules for you (rules {digest[:8]}). They stay in force after compaction:"
    )
    lines = [head, *(f"- {_sentence(catalog.get(r['key']), r['value'])}" for r in rules)]
    text = "\n".join(lines)
    return text if len(text) <= TEXT_MAX else text[: TEXT_MAX - 1] + "…"
