"""python -m hub_teams <command>

  supervise            the team-supervisor loop (launchd runs this): provision runs, restarts, compaction, usage, state reports
  run <run_id>         execute ONE provision run now (what the hub-node `team_launch` action does: the node learns only the run id)
  status               what this host's registry holds (teams, status)
Env: HUB_URL (http://127.0.0.1:8700), HUB_MACHINE (host name, default mini), TEAMS_STATE_DIR, TEAM_TICK_S (5).
"""

from __future__ import annotations

import json
import os
import sys
import time

from hub_teams import runtime
from hub_teams.registry import Registry


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else ""
    if cmd == "status":
        reg = Registry()
        print(json.dumps({s: reg.status(s) for s in reg.slugs()}))
        return 0
    if cmd == "supervise":
        sup = runtime.build()
        tick = float(os.environ.get("TEAM_TICK_S", "5"))
        while True:
            try:
                sup.tick()
            except Exception as e:  # noqa: BLE001  the supervisor itself never dies
                sup.log("tick_error", error=f"{type(e).__name__}: {str(e)[:120]}")
            time.sleep(tick)
    if cmd == "run" and len(argv) == 2:
        sup = runtime.build()
        sup.api.claim_run(argv[1], "hub-node@" + sup.host)
        sup._execute(
            argv[1], str((sup.api.get_spec(argv[1]).get("run") or {}).get("action", "create"))
        )
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
