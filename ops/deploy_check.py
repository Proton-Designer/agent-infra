"""A deploy must not roll back for somebody else's fault. `python3 -I -S ops/deploy_check.py indexer` reads the Brain indexer's
/healthz answer on stdin and prints one word: ok | outside:<google|neo4j|network> | ours | unknown (nothing proven yet).
`ops/deploy_check.py ended` reads the hub's /readyz answer and prints the names of the loops that have ended, one a line.
Standard library only."""

from __future__ import annotations

import json
import sys

TRIED_S = (
    150  # the indexer tries again after 45 s, then 90 s: a loop that tried within this is alive
)


def indexer(body: str) -> str:
    try:
        got = json.loads(body)
        healthy, source, tried = (
            got.get("healthy"),
            got.get("error_source"),
            got.get("seconds_since_try"),
        )
    except (ValueError, AttributeError):
        return "unknown"
    if healthy is True:
        return "ok"
    if source == "ours":
        return "ours"
    if source in ("google", "neo4j", "network") and isinstance(tried, (int, float)):
        return f"outside:{source}" if tried <= TRIED_S else "unknown"
    return "unknown"


def ended(body: str) -> list[str]:
    try:
        late = json.loads(body).get("late") or []
        return sorted({str(p.get("part")) for p in late if p.get("ended") is True})
    except (ValueError, AttributeError, TypeError):
        return []


if __name__ == "__main__":
    if sys.argv[1:] == ["indexer"]:
        print(indexer(sys.stdin.read()))
    elif sys.argv[1:] == ["ended"]:
        print("".join(f"{name}\n" for name in ended(sys.stdin.read())), end="")
    else:
        sys.exit("usage: deploy_check.py indexer|ended < body")
