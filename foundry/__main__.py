"""`python -m foundry list | run <name> [--json '{...}'] | approve <name>` (also scripts/foundry)."""

from __future__ import annotations

import argparse
import json
import sys

import foundry
from hubkit import ApiError, Hub


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="foundry", description=__doc__)
    sub = p.add_subparsers(dest="do", required=True)
    sub.add_parser("list")
    one = sub.add_parser("run")
    one.add_argument("name")
    one.add_argument("--json", default="{}", help="the input, as one JSON object")
    sub.add_parser("approve").add_argument("name")
    a = p.parse_args(argv)
    try:
        if a.do == "list":
            for name in foundry.names():
                print(f"{name}: {' '.join(str(foundry.manifest(name)['description']).split())}")
            return 0
        if a.do == "approve":
            by = foundry.may_approve(Hub())
            print(f"approved {a.name} {foundry.approve(a.name, by)[:12]} by {by}")
            return 0
        try:
            given = json.loads(a.json)
        except ValueError:
            raise foundry.Refused("--json is not JSON") from None
        got = foundry.run(a.name, given)
        print(json.dumps(got["output"], indent=1))
        return 0 if got["ok"] else 1
    except (foundry.Refused, ApiError) as e:
        print(f"foundry: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
