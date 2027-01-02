"""The two programs the drill puts first: `launchctl` for everything of the copy, `uv` for its own deploy.

`launchctl`: every label `com.agent-infra.<x>` becomes the drill's `com.agent-infra-drill.<x>`, a plist is loaded only as a copy
with that label, and anything else is refused. So the real `prod.sh deploy`, with its live labels written into it, can only reach
the copy. `uv`: `sync` does nothing (the drill's own Python serves), and `ops` answers for the copy: its ports, and plists that
run the DEPLOYED code."""

from __future__ import annotations

LAUNCHCTL = """#!{python}
import json, os, plistlib, signal, sys
ROOT, LIVE, DRILL = {root!r}, "com.agent-infra.", {prefix!r}
verb, args = sys.argv[1] if len(sys.argv) > 1 else "", sys.argv[2:]

def refuse(why):
    print("drill launchctl refuses: " + why, file=sys.stderr)
    sys.exit(64)

def flag(name):
    return os.path.join(ROOT, "state", name)

def mapped(label):
    # the one job of the keeper's table that is not ours by name: only a copy that made a stand-in of its own has one to reach
    if label == "sh.brew.ollama" and os.path.exists(flag("ollama_standin")):
        return DRILL + "ollama"
    if not label.startswith(LIVE) or "/" in label:
        refuse("label " + label)
    return DRILL + label[len(LIVE):]

def target(value):
    domain, _, label = value.rpartition("/")
    if domain != "gui/%d" % os.getuid():
        refuse("domain " + domain)
    return domain + "/" + mapped(label)

if verb in ("print", "bootout", "kickstart") and len(args) == 1:
    os.execv("/bin/launchctl", ["launchctl", verb, target(args[0])])
if verb == "kickstart" and len(args) == 2 and args[0] == "-k":  # heartbeat.sh, for a keeper that hangs
    os.execv("/bin/launchctl", ["launchctl", verb, "-k", target(args[1])])
if verb == "kill" and len(args) == 2 and args[0] == "SIGTERM":
    os.execv("/bin/launchctl", ["launchctl", verb, args[0], target(args[1])])
if verb == "bootstrap" and len(args) == 2 and args[0] == "gui/%d" % os.getuid():
    real = os.path.realpath(args[1])
    if not real.startswith(os.path.realpath(ROOT) + os.sep):
        refuse("a plist outside the copy: " + args[1])
    with open(real, "rb") as f:
        spec = plistlib.load(f)
    live = spec["Label"]
    spec["Label"] = mapped(live)
    name = live[len(LIVE):]
    if name == "hub" and os.path.exists(flag("kill_at_bootstrap")):
        os.unlink(flag("kill_at_bootstrap"))
        if os.getpgrp() != int(os.environ["DRILL_PGRP"]):  # the deploy's own group, never the drill's
            os.killpg(os.getpgrp(), signal.SIGKILL)
        refuse("asked to kill the drill itself")
    left = flag("fail_bootstrap_" + name)
    if os.path.exists(left):
        n = int(open(left).read())
        if n > 0:
            open(left, "w").write(str(n - 1))
            print("Bootstrap failed: 5: Input/output error", file=sys.stderr)
            sys.exit(5)
    # a plist a release script wrote (the keeper's installer) carries none of the copy's settings: without these the job would
    # take the live data folder and the real launchctl
    if os.path.exists(flag("force_env.json")):
        with open(flag("force_env.json")) as f:
            spec.setdefault("EnvironmentVariables", dict()).update(json.load(f))
    elif "AGENT_INFRA_DATA" not in spec.get("EnvironmentVariables", dict()) and name in ("keeper", "heartbeat", "watchdog"):
        refuse("no settings of the copy for " + name)
    out = os.path.join(ROOT, "jobs", spec["Label"] + ".plist")
    with open(out, "wb") as f:
        plistlib.dump(spec, f)
    os.execv("/bin/launchctl", ["launchctl", "bootstrap", args[0], out])
refuse(" ".join([verb, *args]))
"""

UV = """#!{python}
import json, os, plistlib, sqlite3, sys
args = sys.argv[1:]
with open({settings!r}) as f:
    s = json.load(f)
if args[:1] == ["sync"]:
    # a release has a real .venv, as in production: the keeper looks for it (ops/venv_repair.py). By the real uv, from its cache
    os.execve(s["uv"], [s["uv"], *args], {{**os.environ, **s["uv_env"], "UV_OFFLINE": "1"}})
if "ops" not in args:
    sys.exit(0)  # the hub commands of a deploy
rest = args[args.index("ops") + 1:]
what = rest[0]
if what == "migrations":  # the real question, asked of the release's range
    sys.path.insert(0, s["drill"])
    from ops.__main__ import main
    sys.exit(main(rest))
elif what == "ports":
    print(s["ports"][rest[1]])
elif what == "url":
    print("http://127.0.0.1:%d/healthz" % s["ports"][rest[1]])
elif what == "backup":
    src = sqlite3.connect(s["db"])
    dst = sqlite3.connect(os.path.join(s["root"], "state", "backup.db"))
    src.backup(dst)
elif what == "render":
    out, here = rest[rest.index("--out") + 1], os.getcwd()
    sys.path.insert(0, s["drill"])
    from scripts.breakit import copy
    from pathlib import Path
    for name, port in s["ports"].items():
        if name == "hub":
            argv = [s["python"], "-m", "hub.serve", "--host", "127.0.0.1", "--port", str(port)]
        else:
            argv = [s["python"], "-P", os.path.join(s["drill"], "scripts", "breakit", "standin.py"), name, str(port), os.path.join(s["root"], "state")]
        label = "com.agent-infra." + name
        log = os.path.join(s["root"], "logs", name + ".log")
        spec = {{
            "Label": label, "ProgramArguments": copy.chain(Path(here), argv, name, Path(s["data"]), "on"),
            "WorkingDirectory": here, "EnvironmentVariables": {{**s["env"], "PYTHONPATH": here}}, "RunAtLoad": True, "KeepAlive": True,
            "ThrottleInterval": 10, "StandardOutPath": log, "StandardErrorPath": log,
        }}
        with open(os.path.join(out, label + ".plist"), "wb") as f:
            plistlib.dump(spec, f)
"""
