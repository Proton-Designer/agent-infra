"""The rule catalog: what a rule can say. Code, not rows an API can edit: a value type, which direction is stricter,
the words an agent reads, and how each platform can enforce it. Migration 045 stores a copy for SQL readers; this is
the one the resolver uses (tests keep them equal)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

PLATFORMS = ("claude_code", "claude_ai", "gemini", "codex", "other")
CUSTOM_MAX = 500


@dataclass(frozen=True)
class Entry:
    key: str
    title: str
    description: str
    value_type: str  # bool | int | enum | text
    default: Any
    stricter: Any  # "true" | "lower" | "higher" | [loosest, ..., strictest] | None
    say: Any  # bool: {True: line, False: line}; int: template with {value}; enum: {choice: line}
    enforced: tuple[
        str, str, str, str, str
    ]  # per PLATFORMS: tools | hub | net (acted on afterwards) | reminder | na
    choices: tuple[str, ...] = ()
    min: int | None = None
    max: int | None = None

    def enforcement(self) -> dict[str, str]:
        return dict(zip(PLATFORMS, self.enforced, strict=True))

    def public(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "description": self.description,
            "value_type": self.value_type,
            "choices": list(self.choices),
            "default": self.default,
            "min": self.min,
            "max": self.max,
            "stricter": self.stricter,
            "enforcement": self.enforcement(),
        }


_REMIND = ("reminder", "reminder", "reminder", "reminder", "reminder")
_HUB = ("hub", "hub", "hub", "hub", "hub")
_NET = (
    "net",
    "net",
    "net",
    "net",
    "net",
)  # the hub moves, flags or compacts afterwards: nothing is refused up front
_CC_TOOLS = ("tools", "reminder", "reminder", "reminder", "reminder")


def _flag(key: str, title: str, description: str, on: str, off: str, enforced: tuple) -> Entry:
    return Entry(key, title, description, "bool", False, "true", {True: on, False: off}, enforced)


CATALOG: dict[str, Entry] = {
    e.key: e
    for e in (
        _flag(
            "no_subagents",
            "No subagents",
            "The agent may not start subagents, forks or background agents.",
            "Never start subagents, forks or background agents (the Agent and Task tools).",
            "Subagents are allowed.",
            _CC_TOOLS,
        ),
        _flag(
            "pipeline_hygiene",
            "Keep task cards current",
            "Cards are updated when work starts, merges, deploys or blocks. The hub also moves them from git and deploys.",
            "Keep your task card current: update it when you start, finish, merge, deploy or are blocked.",
            "Task card updates are not required.",
            _NET,
        ),
        Entry(
            "compact_at_pct",
            "Compact at",
            "Compact the context when it reaches this percentage.",
            "int",
            55,
            "lower",
            "Compact your context when it reaches {value}%.",
            ("net", "na", "na", "reminder", "reminder"),
            min=20,
            max=95,
        ),
        _flag(
            "commit_identity",
            "Commit as the owner",
            "Commits use the repository's configured owner identity, with no AI co-author trailers.",
            "Commit as the owner's configured git identity, with no AI co-author trailers.",
            "No commit identity rule.",
            _REMIND,
        ),
        _flag(
            "no_push_main",
            "No push to main",
            "The agent may not push to the main branch.",
            "Never push to the main branch.",
            "Pushing to main is allowed.",
            _CC_TOOLS,
        ),
        _flag(
            "no_destructive_git",
            "No destructive git",
            "No hard resets, forced pushes or forced cleans.",
            "No destructive git: no hard reset, forced push or forced clean.",
            "Destructive git commands are allowed.",
            _CC_TOOLS,
        ),
        _flag(
            "no_questions_to_owner",
            "No questions to the owner",
            "Decide and record the choice instead of asking.",
            "Do not ask the owner questions: decide, record the choice, and carry on.",
            "You may ask the owner questions.",
            _REMIND,
        ),
        Entry(
            "owner_notify",
            "Notifying the owner",
            "How much may interrupt the owner.",
            "enum",
            "all",
            ["all", "urgent_only", "none"],
            {
                "all": "You may notify the owner when it helps.",
                "urgent_only": "Notify the owner only for something urgent.",
                "none": "Do not notify the owner.",
            },
            _REMIND,
            choices=("all", "urgent_only", "none"),
        ),
        Entry(
            "max_tasks_in_flight",
            "Tasks in flight",
            "At most this many claimed tasks at once.",
            "int",
            1,
            "lower",
            "Have at most {value} task(s) in flight at once.",
            _NET,
            min=1,
            max=50,
        ),
        Entry(
            "report_max_lines",
            "Report length",
            "Reports are at most this many lines.",
            "int",
            5,
            "lower",
            "Keep reports to {value} lines or fewer.",
            _REMIND,
            min=1,
            max=200,
        ),
        _flag(
            "quiet_hours_no_wakes",
            "No wakes (quiet)",
            "The hub does not wake the agent while this is in force; while an unread message of the owner is waiting for it (a DM, a mention, a room it follows fully) it is woken.",
            "Quiet time: the hub will not wake you; do not wake or ping other agents unless it cannot wait.",
            "Wakes are allowed.",
            _HUB,
        ),
    )
}


def is_custom(key: str) -> bool:
    return key.startswith("custom:")
