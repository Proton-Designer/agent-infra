"""Read a compact channel block back (TASK-177): (header line, extra lines, body) with the markup escapes undone."""

from __future__ import annotations

from hub_channel.push import OWNER_LINE


def parse(content: str) -> tuple[str, list[str], str]:
    s = content.replace("\\u003c", "<").replace("\\u003e", ">").replace("\\u0026", "&")
    lines = s.split("\n")
    if OWNER_LINE in lines:
        i = lines.index(OWNER_LINE)
        return lines[0], lines[1:i], "\n".join(lines[i + 1 :])
    i = next(i for i, ln in enumerate(lines) if i and (ln.startswith("| ") or ln == "|"))
    return (
        lines[0],
        lines[1:i],
        "\n".join(ln[2:] if ln.startswith("| ") else ln[1:] for ln in lines[i:]),
    )
