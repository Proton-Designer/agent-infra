"""Gemini-safe tool schemas (TASK-111).

Gemini turns each MCP tool's `inputSchema` into a function declaration (an OpenAPI 3.0 subset, a protobuf Schema). Keywords it has no
field for (`additionalProperties`, `default`, `title`, `$schema`, `$defs`, unions via `anyOf`, type lists such as ["string","null"]) make
the model request fail with a 400 "Unknown name ..." for the WHOLE tool list, which the Gemini app shows as a call that spins forever.
Listing works (the tool list is only stored); the first prompt is what breaks. The hub validates arguments with its own pydantic models,
so loosening what is ADVERTISED to Gemini never loosens what is ACCEPTED.

Applied only for agents of kind `gemini` (other clients keep the exact schemas)."""

from __future__ import annotations

from typing import Any

DROP = frozenset(
    {
        "title",
        "default",
        "additionalProperties",
        "$schema",
        "$id",
        "$defs",
        "definitions",
        "examples",
        "unevaluatedProperties",
    }
)


def _is_null(branch: Any) -> bool:
    return isinstance(branch, dict) and branch.get("type") == "null"


def clean(node: Any) -> Any:
    """A copy of a JSON schema reduced to the subset Gemini accepts."""
    if isinstance(node, list):
        return [clean(x) for x in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for key in ("anyOf", "oneOf"):
        branches = node.get(key)
        if isinstance(branches, list) and branches:
            real = [b for b in branches if not _is_null(b)]
            pick = clean(
                real[0] if real else {"type": "string"}
            )  # first real branch (a union of several is advertised as its first member)
            out.update(pick if isinstance(pick, dict) else {})
            if len(real) < len(branches):
                out["nullable"] = True
    for k, v in node.items():
        if k in DROP or k in ("anyOf", "oneOf", "allOf"):
            continue
        if k == "type" and isinstance(v, list):
            real_types = [t for t in v if t != "null"]
            out["type"] = real_types[0] if real_types else "string"
            if len(real_types) < len(v):
                out["nullable"] = True
        elif k == "properties" and isinstance(v, dict):
            out["properties"] = {name: clean(sub) for name, sub in v.items()}
        elif k == "required" and isinstance(v, list):
            out["required"] = list(v)
        else:
            out[k] = clean(v)
    if "description" not in out and isinstance(node.get("description"), str):
        out["description"] = node["description"]
    return out
