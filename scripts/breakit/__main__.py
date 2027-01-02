"""`python -m scripts.breakit [row ...] --out DIR`: break the copy row by row and write what happened. No row named: all.
`--list` names them; `down` ends whatever an earlier run left. A run in which every row ended as it should removes its own
folder (`--keep` keeps it); any other run keeps it, for the logs.

Run it in the drill lane, two rows a call: `agent-job drill -- <python> -m scripts.breakit <row> <row> --out DIR`. A run mostly
waits, so it has a slot of its own there; its unit tests are a test like any other (`agent-job test -- pytest ...`)."""

from __future__ import annotations

import argparse
import json
import shutil
import time
import traceback
from pathlib import Path

from scripts.breakit import (  # noqa: F401 (rows_* register)
    copy,
    rows,
    rows_between,
    rows_brain,
    rows_days,
    rows_deploy,
    rows_door,
    rows_files,
    rows_flaps,
    rows_guard,
    rows_incidents,
    rows_keeper,
    rows_measure,
    rows_memory,
    rows_neo4j,
    rows_node,
    rows_onehub,
    rows_proof,
    rows_release,
    rows_renew,
    rows_signin,
    rows_team,
    rows_tell,
    rows_venv,
    rows_versions,
    table,
)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="scripts.breakit")
    p.add_argument("rows", nargs="*")
    p.add_argument("--out", type=Path)
    p.add_argument("--list", action="store_true")
    p.add_argument("--keep", action="store_true", help="keep the run folder even when all is well")
    a = p.parse_args(argv)
    if a.list:
        for key, (mechanic, broken, _) in rows.ROWS.items():
            print(f"{key:22} {mechanic}: {broken}")
        return 0
    if a.rows == ["down"]:
        copy.Copy().close()
        return 0
    wanted = a.rows or list(rows.ROWS)
    if unknown := [k for k in wanted if k not in rows.ROWS]:
        p.error(f"no such row: {', '.join(unknown)}")
    if not a.out:
        p.error("--out: where the results and the table go")
    a.out.mkdir(parents=True, exist_ok=True)
    c = copy.Copy()
    odd = False
    try:
        c.prepare()
        for key in wanted:
            mechanic, broken, fn = rows.ROWS[key]
            r = rows.Result(
                key, mechanic, broken, run=f"{time.strftime('%d %b %H:%M')} {c.root.name}"
            )
            print(f"--- {key}: {broken}", flush=True)
            try:
                rows.settle(c)
                fn(c, r)
            except Exception as e:  # noqa: BLE001 (a row that could not be run stays empty; the others still run)
                traceback.print_exc()
                r.colour, r.note = rows.EMPTY, f"not run: {type(e).__name__}: {e}"[:300]
            odd = odd or r.colour != rows.expected(key)
            print(json.dumps(r.dict()), flush=True)
            with (a.out / "rows.jsonl").open("a") as f:
                f.write(json.dumps(r.dict()) + "\n")
            (a.out / "table.md").write_text(table.render(table.read(a.out / "rows.jsonl")))
    finally:
        print("ended:", c.close(), flush=True)
    if not (odd or a.keep or c.reused):  # an interrupted run does not come here
        shutil.rmtree(c.root, ignore_errors=True)
        print(f"removed {c.root.name}: every row ended as it should (--keep keeps it)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
