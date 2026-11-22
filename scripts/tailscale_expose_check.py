#!/usr/bin/env python3
"""Decide whether what Tailscale publishes is exactly what ADR 0010 allows. Standard library only.

    tailscale_expose_check.py check SERVE_STATUS.json STATUS.json [--require] [--require-neo4j] [--require-ssh] [--require-vnc]
    tailscale_expose_check.py dns STATUS.json
    tailscale_expose_check.py ports SERVE_STATUS.json      prints `neo4j=on|off ssh=on|off vnc=on|off`
    tailscale_expose_check.py sshd-auth                    exit 0 only if sshd is key-only (reads `sshd -G`)
    tailscale_expose_check.py neo4j-auth                   exit 0 only if Neo4j REFUSES an unauthenticated request

`SERVE_STATUS.json` is `tailscale serve status --json` (the ipn.ServeConfig: TCP, Web, AllowFunnel,
Foreground; Serve and Funnel share one config), `STATUS.json` is `tailscale status --json`.

The only funnelled thing allowed: `<this node's DNSName>:443` whose ONLY handler is `/` proxying
http://127.0.0.1:8720 (the public app). Anything else funnelled (another port, 8443, an extra path,
another target, a TCP forward, a funnel inside a foreground config) is a violation: exit 1, loudly.
That includes the private remote-access ports (TASK-039): Neo4j Browser https:7473 -> http://127.0.0.1:7474 and bolt
tcp:7687 -> 127.0.0.1:7687 are TAILNET-ONLY; if either is funnelled it is a violation.
Likewise tcp:22 (Remote Login) and tcp:5900 (Screen Sharing) -> 127.0.0.1 are tailnet-only Serve forwards.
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
SSH_PORT, VNC_PORT = "22", "5900"  # Remote Login / Screen Sharing, raw TCP forwards, tailnet-only
SSH_TARGET, VNC_TARGET = "127.0.0.1:22", "127.0.0.1:5900"
PRIVATE_TCP = {
    NEO4J_BOLT_PORT: NEO4J_BOLT_TARGET,
    SSH_PORT: SSH_TARGET,
    VNC_PORT: VNC_TARGET,
}  # the ONLY private forwards we install; any other forward is a WARN
NEO4J_PORTS = (NEO4J_WEB_PORT, NEO4J_BOLT_PORT)
SHELL_PORTS = (SSH_PORT, VNC_PORT)


def norm_tcp(fwd: str) -> str:
    """A TCPForward target: `127.0.0.1:7687` (a `tcp://` prefix is tolerated: the live shape is not verified yet).
    Only for TCPForward values: the web-handler rule (norm_target) stays strict about its own spellings."""
    f = fwd.strip()
    return f.removeprefix("tcp://").rstrip("/")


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
                elif port in SHELL_PORTS:
                    why = f"remote login (port {port}: ssh/screen sharing) is tailnet-only and must never be funnelled"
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
        fwd = norm_tcp(str((t or {}).get("TCPForward") or ""))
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
    bolt_ok = norm_tcp(str(tcp.get("TCPForward") or "")) == NEO4J_BOLT_TARGET
    return web_ok and bolt_ok


def tcp_forward_ok(cfg: dict[str, Any], port: str, target: str) -> bool:
    t = (cfg.get("TCP") or {}).get(port) or {}
    return norm_tcp(str(t.get("TCPForward") or "")) == target


def published(cfg: dict[str, Any]) -> dict[str, bool]:
    return {
        "neo4j": neo4j_published(cfg),
        "ssh": tcp_forward_ok(cfg, SSH_PORT, SSH_TARGET),
        "vnc": tcp_forward_ok(cfg, VNC_PORT, VNC_TARGET),
    }


def neo4j_auth_probe() -> tuple[int, str]:
    """(0, ..) only if Neo4j answers an UNauthenticated request with 401/403. 1 = auth is OFF (it answered), 2 = could
    not tell. Nothing is sent but an empty transaction; no credentials are ever read or printed."""
    import os
    import urllib.error
    import urllib.request

    base = os.environ.get("NEO4J_HTTP_URL", "http://127.0.0.1:7474").rstrip("/")
    req = urllib.request.Request(  # noqa: S310 (loopback http)
        f"{base}/db/neo4j/tx/commit",
        data=b'{"statements":[]}',
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
            return (
                1,
                f"Neo4j answered an UNauthenticated request (HTTP {r.status}): authentication is OFF",
            )
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return 0, "Neo4j refuses unauthenticated requests"
        return 2, f"cannot tell whether Neo4j authentication is on (HTTP {e.code})"
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return 2, f"cannot reach Neo4j to check its authentication ({type(e).__name__})"


def sshd_password_auth() -> tuple[int, str]:
    """(0, ..) key-only; (1, ..) password/keyboard-interactive login is ON; (2, ..) cannot tell. Reads the effective
    config with `sshd -G` (no root needed); nothing is changed. SSHD_BIN overrides the binary (tests)."""
    import os
    import subprocess

    exe = os.environ.get("SSHD_BIN") or "sshd"
    try:
        p = subprocess.run(
            [exe, "-G"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return 2, "cannot run `sshd -G` to read the effective sshd config"
    conf = {}
    for line in p.stdout.splitlines():
        k, _, v = line.partition(" ")
        conf[k.lower()] = v.strip().lower()
    if p.returncode != 0 or "passwordauthentication" not in conf:
        return 2, "cannot read the effective sshd config (`sshd -G` failed)"
    on = [
        k
        for k in ("passwordauthentication", "kbdinteractiveauthentication")
        if conf.get(k) == "yes"
    ]
    if on:
        return 1, "sshd allows password login (" + ", ".join(
            on
        ) + "): any tailnet node that can reach :22 may guess it"
    return 0, "sshd is key-only"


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
    if len(argv) >= 3 and argv[1] == "ports":
        try:
            cfg = json.load(open(argv[2])) or {}
        except (OSError, ValueError):
            print("unreadable", file=sys.stderr)
            return 1
        print(" ".join(f"{k}={'on' if v else 'off'}" for k, v in published(cfg).items()))
        return 0
    if len(argv) >= 2 and argv[1] == "sshd-auth":
        rc, msg = sshd_password_auth()
        print(msg, file=sys.stdout if rc == 0 else sys.stderr)
        return rc
    if len(argv) >= 2 and argv[1] == "neo4j-auth":
        rc, msg = neo4j_auth_probe()
        print(msg, file=sys.stdout if rc == 0 else sys.stderr)
        return rc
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
        pub = published(cfg)
        print(
            f"INFO remote login (tailnet only): ssh :22 {'ON' if pub['ssh'] else 'off'}, "
            f"screen sharing :5900 {'ON' if pub['vnc'] else 'off'}"
        )
        for flag, key in (("--require-ssh", "ssh"), ("--require-vnc", "vnc")):
            if flag in argv and not pub[key]:
                print(f"FAIL {flag}: the tcp forward is not published", file=sys.stderr)
                return 5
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
