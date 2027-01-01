"""Register agent (TASK-184): the console's way to create a local agent identity and to connect a cloud assistant.

A local agent is created through the SAME service as `POST /v1/agents` (`hub.agents.service.create_permanent`): the same
tier ceilings, scope checks and audit row, plus a `console.agent_create` audit row naming the owner. The token is shown
once in the response and stored nowhere (only its hash). Cloud assistants never get a token here: they connect over OAuth
and the owner approves them (the existing pending-requests panel)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from hub.agents.label import owner_label
from hub.auth import scopes as sc

ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
# What a person may self-register here. `human`/`system` carry meaning and `subagent`/`spectre`/cloud kinds have their own
# paths; the owner tier is reserved for `ayman`.
LOCAL_KINDS: tuple[tuple[str, str], ...] = (
    ("claude_code", "Claude Code session"),
    ("sdk_worker", "Script or worker"),
    ("claude_routine", "Scheduled routine"),
    ("voice", "Voice assistant"),
)
TIERS: tuple[tuple[str, str], ...] = (
    ("local", "Local: one of your own machines (default)"),
    ("external", "External: read and send only"),
)
# Default grants: `local` is the CLI's tier maximum minus the powers that are never handed down; `external` is its whole ceiling.
_NEVER = frozenset({"agents:spawn", "hub:provision", "hub:teams", "auth:introspect", "admin"})
MACHINES = ("mini", "macbook", "other")
VENDORS: tuple[tuple[str, str, str], ...] = (
    (
        "Claude",
        "claude.ai",
        "Settings, Connectors, Add custom connector. Paste the address, then approve the request here.",
    ),
    (
        "ChatGPT",
        "ChatGPT",
        "Settings, Connectors, Advanced, Developer mode, Add. Paste the address, then approve the request here.",
    ),
    (
        "Gemini",
        "Gemini",
        "Add a custom MCP server or extension and paste the address, then approve the request here.",
    ),
    (
        "Perplexity",
        "Perplexity",
        "Settings, Connectors, Add custom connector. Paste the address, then approve the request here.",
    ),
)


@dataclass(frozen=True)
class Form:
    id: str
    display_name: str
    kind: str
    tier: str
    machine: str
    purpose: str

    @property
    def label(self) -> str:
        return owner_label(self.id, self.display_name)


def default_scopes(tier: str) -> list[str]:
    return sorted(sc.TIER_MAX_SCOPES.get(tier, frozenset()) - _NEVER - sc.BY_OWNER_ONLY)


def clean_line(s: str, n: int) -> str:
    """One line, no control characters, capped."""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", s or "").strip()[:n]


def validate(
    id: str, display_name: str, kind: str, tier: str, machine: str, purpose: str
) -> tuple[Form | None, str]:
    """(form, '') or (None, a sentence to show). Nothing here is trusted: it is the owner's typing, but it is still checked."""
    id = (id or "").strip().lower()
    if not ID_RE.match(id):
        return (
            None,
            "The id is 1 to 64 characters: lowercase letters, digits, dot, dash or underscore, starting with a letter or digit.",
        )
    if id in {"ayman", "system"}:
        return None, f"{id} is a reserved identity."
    if kind not in {k for k, _ in LOCAL_KINDS}:
        return None, "Pick a kind from the list."
    if tier not in {t for t, _ in TIERS}:
        return None, "Pick a tier from the list."
    name = clean_line(display_name, 60)
    mach = clean_line(machine, 32).lower()
    if mach and not re.match(r"^[a-z0-9][a-z0-9._-]{0,31}$", mach):
        return None, "The machine name is letters, digits, dot, dash or underscore."
    return Form(id, name, kind, tier, mach, clean_line(purpose, 300)), ""


def snippet(url: str, agent_id: str) -> dict[str, str]:
    """What the new agent needs, with the token left as a variable: the token itself is only ever shown in the one-time panel."""
    return {
        "env": "export HUB_TOKEN=<the token above>\n# keep it out of git: put it in your shell profile or Keychain",
        "mcp": (
            "{\n"
            '  "mcpServers": {\n'
            '    "hub": {\n'
            '      "type": "http",\n'
            f'      "url": "{url}",\n'
            '      "headers": { "Authorization": "Bearer ${HUB_TOKEN}" }\n'
            "    }\n"
            "  }\n"
            "}"
        ),
        "claude": f'claude mcp add --transport http hub {url} --header "Authorization: Bearer $HUB_TOKEN"',
        "note": f"Then ask the agent to call whoami: it should answer {agent_id}.",
    }
