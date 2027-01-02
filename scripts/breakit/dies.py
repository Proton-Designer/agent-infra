"""A service of the drill's copy that does not stay up: `python -m scripts.breakit.dies <file> <module> [args]`.

While the file is there, every start ends itself after the seconds written in it, as a bad release or a missing secret does;
without the file the module runs as ever. One process, as the real job is: launchd's number is the service's own."""

from __future__ import annotations

import os
import runpy
import sys
import threading
import time


def main() -> None:
    fault, module = sys.argv[1], sys.argv[2]
    try:
        with open(fault) as f:
            after = float(f.read())
    except OSError:
        after = None
    if after is not None:
        if after <= 1:
            time.sleep(after)
            raise SystemExit("drill: this service does not start")
        timer = threading.Timer(after, os._exit, (1,))
        timer.daemon = True
        timer.start()
    sys.argv = [module, *sys.argv[3:]]
    runpy.run_module(module, run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
