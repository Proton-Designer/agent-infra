"""W2-4b: read_note against the LIVE graph and Drive (`brain read-bench`): wall time per mode including the Drive fetch.

Read only: read transactions, the indexer's read-only Drive credential, no usage log, no reindex request. The budget flag is set
on an in-process state object, never in any service. What comes out is numbers: no id, title, path or text."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

from brain.eval import latency
from brain.mcp import budget, tools
from brain.mcp.access import RESTRICTED, from_introspection
from brain.mcp.source import NullReindexer
from brain.usage import estimate_tokens

NOTES = 10


def _restricted(domain: str) -> bool:
    return domain == "deen" or any(domain == r or domain.startswith(r + "/") for r in RESTRICTED)


MODES: dict[str, tuple[bool, dict[str, Any]]] = {
    "v1 full": (False, {}),
    "preview": (True, {}),
    "section": (True, {"section": ""}),  # the note's first heading, found in-process
    "full page": (True, {"full": True}),
}


async def measure(reader: Any, source: Any, repeat: int = 3, count: int = NOTES) -> dict[str, Any]:
    access = from_introspection(
        {"agent_id": "read-bench", "tier": "owner", "scopes": ["brain:read", "brain:read_content"]}
    )
    assert access is not None
    listed = await reader.list_notes(access, None, None, None, None, 100)
    ids = sorted(r["drive_id"] for r in listed if not _restricted(str(r.get("domain") or "")))

    def ctx(budgets: bool) -> Any:
        state = SimpleNamespace(reader=reader, source=source, limiter=None, usage=None, budgets=budgets,
                                reindexer=NullReindexer())  # fmt: skip
        request = SimpleNamespace(scope={"brain_access": access, "brain_state": state})
        return SimpleNamespace(request_context=SimpleNamespace(request=request))

    read = tools.REGISTRY["read_note"].fn
    chosen: list[tuple[str, str | None]] = []  # (id, first heading)
    skipped: dict[str, int] = {}
    for drive_id in ids:
        if len(chosen) == count:
            break
        try:
            whole = await read(ctx(False), drive_id=drive_id)
        except Exception as e:  # noqa: BLE001  too large, no text, moved: count the status only
            what = str(e).split(":")[0][:20]
            skipped[what] = skipped.get(what, 0) + 1
            continue
        found = budget.headings(whole["content"])
        chosen.append((drive_id, found[0][1] if found else None))
    times: dict[str, list[float]] = {m: [] for m in [*MODES, "Drive fetch alone"]}
    tokens: dict[str, list[int]] = {m: [] for m in times}
    for _ in range(repeat):
        for drive_id, heading in chosen:
            start = time.perf_counter()
            meta = await source.get_file(drive_id)
            if meta is not None and meta.mime_type != "application/vnd.google-apps.document":
                await source.download(drive_id)
                times["Drive fetch alone"].append((time.perf_counter() - start) * 1000)
                tokens["Drive fetch alone"].append(0)
            for mode, (budgets, kwargs) in MODES.items():
                if "section" in kwargs:
                    if heading is None:
                        continue
                    kwargs = {"section": heading}
                start = time.perf_counter()
                got = await read(ctx(budgets), drive_id=drive_id, **kwargs)
                times[mode].append((time.perf_counter() - start) * 1000)
                tokens[mode].append(estimate_tokens(got))
    return {
        "notes": len(chosen),
        "with_a_heading": sum(h is not None for _, h in chosen),
        "skipped": skipped,
        "modes": {
            m: latency.summary(v) | {"tokens": round(sum(tokens[m]) / len(tokens[m]))}
            for m, v in times.items()
            if v
        },
    }


def table(report: dict[str, Any]) -> str:
    lines = [
        f"{report['notes']} live notes ({report['with_a_heading']} with a heading); skipped: {report['skipped'] or 'none'}"
    ]
    lines.append(f"{'mode':<20} {'n':>4} {'p50 ms':>8} {'p95 ms':>8} {'tokens':>7}")
    for name, s in report["modes"].items():
        lines.append(
            f"{name:<20} {s['samples']:>4} {s['p50_ms']:>8.0f} {s['p95_ms']:>8.0f} {s['tokens']:>7}"
        )
    return "\n".join(lines) + "\n"
