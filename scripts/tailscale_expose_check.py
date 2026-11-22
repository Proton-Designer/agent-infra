#!/usr/bin/env python3
"""Decide whether what Tailscale publishes is exactly what ADR 0010 allows. Standard library only.

    tailscale_expose_check.py check SERVE_STATUS.json STATUS.json [--require] [--require-neo4j]
    tailscale_expose_check.py dns STATUS.json

`SERVE_STATUS.json` is `tailscale serve status --json` (the ipn.ServeConfig: TCP, Web, AllowFunnel,
Foreground; Serve and Funnel share one config), `STATUS.json` is `tailscale status --json`.

The only funnelled thing allowed: `<this node's DNSName>:443` whose ONLY handler is `/` proxying
http://127.0.0.1:8720 (the public app). Anything else funnelled (another port, 8443, an extra path,
another target, a TCP forward, a funnel inside a foreground config) is a violation: exit 1, loudly.
That includes the private remote-access ports (TASK-039): Neo4j Browser https:7473 -> http://127.0.0.1:7474 and bolt
tcp:7687 -> 127.0.0.1:7687 are TAILNET-ONLY; if either is funnelled it is a violation.
Exit 3: `--require` and nothing is funnelled. Exit 4: `--require-neo4j` and the private Neo4j ports are not both
published. Exit 0 otherwise."""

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
NEO4J_WEB_PORT = "7473"  # Neo4j Browser over tailnet HTTPS
NEO4J_WEB_TARGET = "127.0.0.1:7474"
NEO4J_BOLT_PORT = "7687"  # bolt+s (TLS terminated by tailscaled) for the Browser's websocket
NEO4J_BOLT_TARGET = "127.0.0.1:7687"
PRIVATE_WEB = {
    PRIVATE_PORT: PRIVATE_PATHS,
    NEO4J_WEB_PORT: {"/": NEO4J_WEB_TARGET},
}
PRIVATE_TCP = {NEO4J_BOLT_PORT: NEO4J_BOLT_TARGET}
NEO4J_PORTS = (NEO4J_WEB_PORT, NEO4J_BOLT_PORT)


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
                if port == PRIVATE_PORT:
                    why = "the private port 8443 must never be funnelled"
                elif port in NEO4J_PORTS:
                    why = f"Neo4j remote access (port {port}) is tailnet-only and must never be funnelled"
                else:
                    why = f"only {allowed_hp or '<this node>:443'} may be funnelled"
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
    # private Serve ports (8443 hub/brain, 7473 Neo4j Browser): not funnelled (checked above); flag handlers
    # that are not ours
    for hp, web in (cfg.get("Web") or {}).items():
        wanted = PRIVATE_WEB.get(hp.rpartition(":")[2])
        if wanted is None:
            continue
        for path, h in ((web or {}).get("Handlers") or {}).items():
            want = wanted.get(path)
            got = norm_target(str((h or {}).get("Proxy") or ""))
            if want is None or got != want:
                warnings.append(
                    f"private serve {hp}{path} -> {got or h}: not one of ours (tailnet only)"
                )
    for port, t in (cfg.get("TCP") or {}).items():
        fwd = norm_target(str((t or {}).get("TCPForward") or ""))
        if fwd and PRIVATE_TCP.get(port) != fwd and port != FUNNEL_PORT:
            warnings.append(f"private tcp forward :{port} -> {fwd}: not one of ours (tailnet only)")
    return violations, warnings, funnel_ok


def neo4j_published(cfg: dict[str, Any]) -> bool:
    """Both private Neo4j ports are published exactly as apply installs them."""
    web = None
    for hp, w in (cfg.get("Web") or {}).items():
        if hp.rpartition(":")[2] == NEO4J_WEB_PORT:
            web = w
    handlers = (web or {}).get("Handlers") or {}
    web_ok = (
        set(handlers) == {"/"}
        and norm_target(str((handlers["/"] or {}).get("Proxy") or "")) == NEO4J_WEB_TARGET
    )
    tcp = (cfg.get("TCP") or {}).get(NEO4J_BOLT_PORT) or {}
    bolt_ok = norm_target(str(tcp.get("TCPForward") or "")) == NEO4J_BOLT_TARGET
    return web_ok and bolt_ok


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
        remote = neo4j_published(cfg)
        print(
            f"INFO neo4j remote access (tailnet only): {'ON  https://' + dns + ':7473  bolt+s://' + dns + ':7687' if remote else 'off'}"
        )
        if "--require-neo4j" in argv and not remote:
            print(
                "FAIL --require-neo4j: the private Neo4j ports are not both published",
                file=sys.stderr,
            )
            return 4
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
