#!/usr/bin/env python3
"""A fake `tailscale` for tests/scripts/test_tailscale_expose.py. State: $FAKE_TS_STATE (the
ipn.ServeConfig JSON that `tailscale serve status --json` prints); every call is appended to
$FAKE_TS_LOG. Implements just the commands scripts/tailscale-expose.sh uses, with the semantics of
cmd/tailscale/cli/serve_v2.go: funnel/serve set a handler for (https port, path); `funnel` also sets
AllowFunnel[host:port]; `off` removes the handler (and the funnel flag)."""

import json
import os
import sys

DNS = os.environ.get("FAKE_TS_DNS", "mini.tail1234.ts.net")
STATE = os.environ["FAKE_TS_STATE"]
args = sys.argv[1:]
with open(os.environ["FAKE_TS_LOG"], "a") as f:
    f.write(" ".join(args) + "\n")


def load():
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {}


def save(c):
    json.dump(c, open(STATE, "w"))


TCPMODE: dict[str, str | None] = {"mode": None}


def opts(a):
    port, path, target, off = "443", "/", None, False
    for x in a:
        if x.startswith(("--tcp=", "--tls-terminated-tcp=")):
            TCPMODE["mode"] = "tls" if x.startswith("--tls") else "raw"
            port = x.split("=", 1)[1]
        elif x.startswith("--https="):
            port = x.split("=", 1)[1]
        elif x.startswith("--set-path="):
            path = x.split("=", 1)[1]
        elif x == "off":
            off = True
        elif not x.startswith("--"):
            target = x
    return port, path, target, off


if args[:2] == ["status", "--json"]:
    state = os.environ.get("FAKE_TS_BACKEND", "Running")
    print(json.dumps({"BackendState": state, "Self": {"DNSName": DNS + "."}}))
elif args[:3] in (["serve", "status", "--json"], ["funnel", "status", "--json"]):
    print(json.dumps(load()))
elif args and args[0] in ("serve", "funnel"):
    port, path, target, off = opts(args[1:])
    c = load()
    hp = f"{DNS}:{port}"
    web = c.setdefault("Web", {})
    if TCPMODE["mode"]:  # serve --tcp / --tls-terminated-tcp=PORT tcp://host:port [off]
        if off:
            (c.get("TCP") or {}).pop(port, None)
        else:
            if hp in web:
                print("cannot serve TCP; already serving web", file=sys.stderr)
                sys.exit(1)
            t = {"TCPForward": (target or "").removeprefix("tcp://")}
            if TCPMODE["mode"] == "tls":
                t["TerminateTLS"] = DNS
            c.setdefault("TCP", {})[port] = t
        save(c)
        sys.exit(0)
    if off:
        h = web.get(hp, {}).get("Handlers", {})
        h.pop(path, None)
        if not h:
            web.pop(hp, None)
            (c.get("TCP") or {}).pop(port, None)
        if args[0] == "funnel":
            (c.get("AllowFunnel") or {}).pop(hp, None)
    else:
        web.setdefault(hp, {"Handlers": {}})["Handlers"][path] = {"Proxy": target}
        c.setdefault("TCP", {})[port] = {"HTTPS": True}
        if args[0] == "funnel":
            c.setdefault("AllowFunnel", {})[hp] = True
    save(c)
else:
    print("fake tailscale: unsupported", args, file=sys.stderr)
    sys.exit(2)
