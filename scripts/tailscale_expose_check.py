#!/usr/bin/env python3
"""Decide whether what Tailscale publishes is exactly what ADR 0010 allows. Standard library only.

    tailscale_expose_check.py check SERVE_STATUS.json STATUS.json [--require]
    tailscale_expose_check.py dns STATUS.json

`SERVE_STATUS.json` is `tailscale serve status --json` (the ipn.ServeConfig: TCP, Web, AllowFunnel,
Foreground; Serve and Funnel share one config), `STATUS.json` is `tailscale status --json`.

The only funnelled thing allowed: `<this node's DNSName>:443` whose ONLY handler is `/` proxying
http://127.0.0.1:8720 (the public app). Anything else funnelled (another port, 8443, an extra path,
another target, a TCP forward, a funnel inside a foreground config) is a violation: exit 1, loudly.
Exit 3: `--require` and nothing is funnelled. Exit 0 otherwise."""

from __future__ import annotations

import json
import sys
from typing import Any

PUBLIC_TARGET = "127.0.0.1:8720"
FUNNEL_PORT = "443"
PRIVATE_PORT = "8443"
PRIVATE_PATHS = {
    "/": "127.0.0.1:8700",
    "/brain": "127.0.0.1:8710",
}  # hub at the ROOT (absolute redirects)


def norm_target(proxy: str) -> str:
    p = proxy.strip()
    for scheme in ("http://", "https://", "https+insecure://"):
        if p.startswith(scheme):
            p = p[len(scheme) :]
    return p.rstrip("/")


def node_dns(status: dict[str, Any]) -> str:
    return str((status.get("Self") or {}).get("DNSName") or "").rstrip(".").lower()


def evaluate(cfg: dict[str, Any], status: dict[str, Any]) -> tuple[list[str], list[str], bool]:
    """(violations, warnings, funnel_ok): funnel_ok = the allowed funnel is present and exact."""
    dns = node_dns(status)
    violations: list[str] = []
    warnings: list[str] = []
    allowed_hp = f"{dns}:{FUNNEL_PORT}"
    funnel_ok = False
    scopes: list[tuple[str, dict[str, Any]]] = [("config", cfg)]
    scopes += [
        (f"foreground session {k}", v or {}) for k, v in (cfg.get("Foreground") or {}).items()
    ]
    for label, c in scopes:
        for hp, on in (c.get("AllowFunnel") or {}).items():
            if not on:
                continue
            port = hp.rpartition(":")[2]
            if hp.lower() != allowed_hp or not dns:
                why = (
                    "the private port 8443 must never be funnelled"
                    if port == PRIVATE_PORT
                    else (f"only {allowed_hp or '<this node>:443'} may be funnelled")
                )
                violations.append(f"{label}: {hp} is FUNNELLED (public internet): {why}")
                continue
            handlers = ((c.get("Web") or {}).get(hp) or {}).get("Handlers") or {}
            tcp = (c.get("TCP") or {}).get(port) or {}
            if tcp.get("TCPForward") or tcp.get("TerminateTLS"):
                violations.append(
                    f"{label}: {hp} is funnelled as a raw TCP forward, not the public app"
                )
            elif set(handlers) != {"/"}:
                extra = sorted(set(handlers) - {"/"})
                violations.append(
                    f"{label}: {hp} is funnelled with handlers {sorted(handlers)} (extra paths: {extra}); only '/' -> http://{PUBLIC_TARGET}"
                )
            else:
                h = handlers["/"] or {}
                target = norm_target(str(h.get("Proxy") or ""))
                if set(h) - {"Proxy"} or target != PUBLIC_TARGET:
                    violations.append(
                        f"{label}: {hp} funnels {json.dumps(h, sort_keys=True)}; only a proxy to http://{PUBLIC_TARGET} is allowed"
                    )
                else:
                    funnel_ok = funnel_ok or label == "config"
    # private Serve on 8443: not funnelled (checked above); flag handlers that are not ours
    for hp, web in (cfg.get("Web") or {}).items():
        if hp.rpartition(":")[2] != PRIVATE_PORT:
            continue
        for path, h in ((web or {}).get("Handlers") or {}).items():
            want = PRIVATE_PATHS.get(path)
            got = norm_target(str((h or {}).get("Proxy") or ""))
            if want is None or got != want:
                warnings.append(
                    f"private serve {hp}{path} -> {got or h}: not one of ours (tailnet only)"
                )
    return violations, warnings, funnel_ok


def main(argv: list[str]) -> int:
    if len(argv) >= 3 and argv[1] == "dns":
        dns = node_dns(json.load(open(argv[2])))
        if not dns:
            print(
                "no DNSName in `tailscale status --json` (is the node logged in?)", file=sys.stderr
            )
            return 1
        print(dns)
        return 0
    if len(argv) >= 4 and argv[1] == "check":
        try:
            cfg = json.load(open(argv[2])) or {}
            status = json.load(open(argv[3])) or {}
        except (OSError, ValueError) as e:
            print(
                f"FAIL: cannot read the tailscale JSON ({type(e).__name__}); treating as exposed",
                file=sys.stderr,
            )
            return 1
        violations, warnings, ok = evaluate(cfg, status)
        for w in warnings:
            print(f"WARN {w}")
        if violations:
            for v in violations:
                print(f"FAIL {v}", file=sys.stderr)
            print(
                "FAIL the public exposure is NOT what ADR 0010 allows. Fix: scripts/tailscale-expose.sh off, then apply",
                file=sys.stderr,
            )
            return 1
        dns = node_dns(status)
        if ok:
            print(f"OK   funnel https://{dns} -> http://{PUBLIC_TARGET} (public app only)")
            print(f"HUB_PUBLIC_BASE_URL=https://{dns}")
            return 0
        print("OK   nothing is funnelled (the public endpoint is not published)")
        return 3 if "--require" in argv else 0
    print(__doc__, file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv))
