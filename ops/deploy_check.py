"""A deploy must not roll back for somebody else's fault. `python3 -I -S ops/deploy_check.py indexer` reads the Brain indexer's
/healthz answer on stdin and prints one word: ok | outside:<google|neo4j|network> | ours | unknown (nothing proven yet).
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


if __name__ == "__main__":
    if sys.argv[1:] != ["indexer"]:
        sys.exit("usage: deploy_check.py indexer < healthz-body")
    print(indexer(sys.stdin.read()))
