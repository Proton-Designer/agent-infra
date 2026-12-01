"""An in-memory stand-in for the owner API under /v1/rules, in the contract's shapes. It records every call."""

from __future__ import annotations

import copy
from typing import Any

from hub.console.rules import ApiError

HOSTILE = '<img src=x onerror=alert(1)>"quoted"'

CATALOG = [
    {"key": "no_subagents", "title": "No subagents", "description": "No Agent or Task tools.", "value_type": "bool",
     "choices": [], "default": False, "min": None, "max": None, "stricter": "true", "enforcement": {}},
    {"key": "compact_at_pct", "title": "Compact at", "description": "Compact at this fill.", "value_type": "int",
     "choices": [], "default": 55, "min": 20, "max": 95, "stricter": "lower", "enforcement": {}},
    {"key": "owner_notify", "title": "Notifying the owner", "description": "What may interrupt.", "value_type": "enum",
     "choices": ["all", "urgent_only", "none"], "default": "all", "min": None, "max": None,
     "stricter": ["all", "urgent_only", "none"], "enforcement": {}},
]  # fmt: skip


def rule(rid: str, ruleset: str, key: str, value: Any, scope: str = "all", scope_id: str | None = None,
         locked: bool = False, conditions: dict | None = None, note: str = "") -> dict[str, Any]:  # fmt: skip
    return {"id": rid, "ruleset": ruleset, "scope_kind": scope, "scope_id": scope_id, "rule_key": key, "value": value,
            "locked": locked, "conditions": conditions or {}, "note": note}  # fmt: skip


class Fake:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.fail: dict[tuple[str, str], ApiError] = {}
        self.activations: list[dict[str, Any]] = []
        self.violations = [{"id": "v1", "agent_id": "w1", "rule_key": "no_subagents", "detail": HOSTILE,
                            "source": "hook", "at": "2026-11-27T15:00:00Z"}]  # fmt: skip
        self.preview = {
            "agent": "w1", "platform": "claude_code", "teams": ["alpha"], "roles": [], "hash": "a" * 64,
            "loaded_hash": "b" * 64, "loaded_at": "2026-11-27T14:00:00Z", "text": "Never start subagents. " + HOSTILE,
            "active_modes": [{"name": "Overnight build"}],
            "rules": [{"key": "no_subagents", "title": "No subagents", "value": True, "locked": True,
                       "source": {"ruleset": "night", "scope_kind": "team", "scope_id": "alpha"},
                       "enforcement": "tools", "overridden": [{"value": False}]}],
        }  # fmt: skip
        self.rulesets = [
            {"id": "base", "name": "Default", "description": "Always on", "is_default": True, "active_targets": [],
             "schedules": [], "rules": [
                 rule("r1", "base", "compact_at_pct", 55, "platform", "claude_code"),
                 rule("r2", "base", "no_subagents", True, "team", "alpha", locked=True),
                 rule("r3", "base", "custom:house-style", HOSTILE, "agent", "w1", note=HOSTILE)]},
            {"id": "night", "name": "Overnight build", "description": "", "is_default": False, "active_targets": [],
             "rules": [rule("r4", "night", "owner_notify", "urgent_only")],
             "schedules": [{"id": "s1", "ruleset": "night", "target": "team:alpha", "start": "23:00", "end": "08:00",
                            "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], "tz": "America/Chicago",
                            "enabled": False}]},
        ]  # fmt: skip

    def writes(self) -> list[tuple[str, str, Any]]:
        return [
            c for c in self.calls if c[0] != "GET" and c[1] not in ("/affects", "/preview-switch")
        ]

    async def call(self, request, method, path, *, json=None, params=None):  # noqa: ANN001
        self.calls.append((method, path, json))
        body: dict[str, Any] = json or {}
        query: dict[str, Any] = params or {}
        if (method, path) in self.fail:
            raise self.fail[(method, path)]
        if path == "/catalog":
            return {"catalog": copy.deepcopy(CATALOG)}
        if path == "/rulesets" and method == "GET":
            return {"rulesets": copy.deepcopy(self.rulesets)}
        if path.startswith("/rulesets/") and method == "GET":
            found = [r for r in self.rulesets if r["id"] == path.split("/")[2]]
            if not found:
                raise ApiError(404, "no such ruleset")
            return copy.deepcopy(found[0])
        if path == "/rulesets" and method == "POST":
            made = {"id": body["name"].lower().replace(" ", "-"), "name": body["name"], "description": body["description"],
                    "is_default": False, "active_targets": [], "schedules": [], "rules": []}  # fmt: skip
            self.rulesets.append(made)
            return copy.deepcopy(made)
        if path.startswith("/rulesets/") and path.endswith("/rules") and method == "POST":
            ruleset = next(r for r in self.rulesets if r["id"] == path.split("/")[2])
            ruleset["rules"].append(rule(f"n{len(ruleset['rules'])}", ruleset["id"], body["rule_key"], body["value"],
                                         body["scope_kind"], body.get("scope_id"), body.get("locked", False),
                                         body.get("conditions"), body.get("note", "")))  # fmt: skip
            return {"id": ruleset["rules"][-1]["id"]}
        if path == "/activations":
            return {"activations": copy.deepcopy(self.activations)}
        if path == "/violations":
            return {"violations": copy.deepcopy(self.violations)}
        if path == "/preview":
            return {**copy.deepcopy(self.preview), "agent": query["agent"]}
        if path == "/affects":
            reach = ["w1"] if body["scope_kind"] in ("team", "team_role", "agent") else ["w1", "w2"]
            return {"count": len(reach), "agents": reach}
        if path == "/preview-switch":
            under = ["w1"] if body["target"] != "all" else ["w1", "w2"]
            kind, before, after = (
                ("starts", None, "urgent_only")
                if body["ruleset"]
                else ("stops", "urgent_only", None)
            )
            change = {"kind": kind, "key": "owner_notify", "title": "Notifying the owner", "before": before,
                      "after": after, "agents": len(under)}  # fmt: skip
            return {"count": len(under), "agents": under, "changes": [change]}
        if path == "/activate":
            name = next(r["name"] for r in self.rulesets if r["id"] == body["ruleset"])
            self.activations = [{"ruleset": body["ruleset"], "name": name, "target": body["target"],
                                 "started_at": "2026-11-27T05:00:00Z", "until": body.get("until"),
                                 "source": "manual", "by": "ayman"}]  # fmt: skip
        if path == "/deactivate":
            self.activations = []
        return {"id": "new", "activations": copy.deepcopy(self.activations)}
