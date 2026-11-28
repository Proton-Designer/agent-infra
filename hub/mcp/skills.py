"""NATIVE-FIRST P4: hub procedures as MCP skills (the Skills extension, SEP-2640; HUB_MCP_SKILLS=1).

One source: integrations/claude-code/plugin/skills/<name>/SKILL.md. Plugin sessions load those folders natively (their hub
connection speaks the older handshake, which cannot carry skills); this serves the same bytes to MCP clients that speak
2026-07-28 and declare skills, cloud connectors first. A client holds a name and a description; the body is read only on use."""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Sequence
from functools import partial
from pathlib import Path
from typing import Any

import frontmatter
from mcp.server.extension import Extension, MethodBinding, ResourceBinding
from mcp.server.mcpserver.resources import TextResource
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_PARAMS, PaginatedRequestParams, RequestParams

IDENTIFIER = "io.modelcontextprotocol/skills"
FOLDER = Path(__file__).resolve().parents[2] / "integrations" / "claude-code" / "plugin" / "skills"
MAX_BYTES = 20_000  # what Claude Code re-attaches of a skill after a compaction
TTL_MS = 300_000
# the hub tools each procedure tells its reader to call; a skill not listed here is offered nowhere
NEEDS = {
    "hub-handoff": ("write_handoff", "handoff", "move_task", "block_task"),
    "hub-standup": ("list_pipeline", "list_directives", "read_inbox", "move_task", "block_task"),
    "hub-directive-brief": (
        "get_directive", "get_directive_file", "ack_directive", "ask_directive", "report_directive", "add_pipeline_task",
    ),
}  # fmt: skip
ON = False


def configure(on: bool) -> None:
    global ON
    ON = on


class SkillUri(RequestParams):
    uri: str


def load(folder: Path = FOLDER) -> list[dict[str, Any]]:
    """Each skill's list entry, with its text under "text". A skill whose name is not its folder's is left out."""
    out = []
    for path in sorted(folder.glob("*/SKILL.md")):
        raw = path.read_bytes()
        meta = dict(frontmatter.loads(raw.decode()).metadata)
        if (
            meta.get("name") != path.parent.name
            or not meta.get("description")
            or len(raw) > MAX_BYTES
        ):
            continue
        uri = f"skill://{path.parent.name}/SKILL.md"
        digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
        out.append(
            {
                "uri": uri,
                "frontmatter": meta,
                "resources": [{"uri": uri, "digest": digest, "size": len(raw)}],
                "text": raw.decode(),
            }
        )
    return out


def _entry(skill: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in skill.items() if k != "text"}


class Skills(Extension):
    identifier = IDENTIFIER

    def __init__(self, found: list[dict[str, Any]]) -> None:
        self.skills = found

    def resources(self) -> Sequence[ResourceBinding]:
        return [
            ResourceBinding(
                TextResource(
                    uri=s["uri"],
                    name=s["frontmatter"]["name"],
                    description=str(s["frontmatter"]["description"]),
                    mime_type="text/markdown",
                    text=s["text"],
                )
            )
            for s in self.skills
        ]

    def methods(self) -> Sequence[MethodBinding]:
        return [
            MethodBinding("skills/list", PaginatedRequestParams, partial(_list, self.skills)),
            MethodBinding("skills/get", SkillUri, partial(_get, self.skills)),
        ]


def extensions(tools: Collection[str], folder: Path = FOLDER) -> list[Extension] | None:
    """The extension for a tool set that has `tools`: only the skills it can follow, nothing declared when there is none."""
    if not ON:
        return None
    usable = [
        s
        for s in load(folder)
        if (need := NEEDS.get(s["frontmatter"]["name"])) and set(need) <= set(tools)
    ]
    return [Skills(usable)] if usable else None


async def _list(skills: list[dict[str, Any]], ctx: Any, params: Any) -> dict[str, Any]:
    return {
        "resultType": "complete",
        "skills": [_entry(s) for s in skills],
        "ttlMs": TTL_MS,
        "cacheScope": "public",  # the same procedures for everyone: nothing of any agent in them
    }


async def _get(skills: list[dict[str, Any]], ctx: Any, params: SkillUri) -> dict[str, Any]:
    for s in skills:
        if s["uri"] == params.uri:
            return {"resultType": "complete", "skill": _entry(s)}
    raise MCPError(code=INVALID_PARAMS, message="no such skill")
