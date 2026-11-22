"""scripts/tailscale-expose.sh against a fake `tailscale` (never touches a real tailnet): what apply
installs, idempotence, and `check` failing loudly on every exposure ADR 0010 forbids."""

from __future__ import annotations

import http.server
import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "tailscale-expose.sh"
FAKE = Path(__file__).with_name("fake_tailscale.py")
DNS = "mini.tail1234.ts.net"


class FakeNeo4jHttp(http.server.BaseHTTPRequestHandler):
    status = 401  # what an unauthenticated POST gets; tests flip it to 200 (auth OFF)

    def do_POST(self) -> None:
        self.send_response(FakeNeo4jHttp.status)
        self.end_headers()

    def log_message(self, *a: object) -> None:
        pass


@pytest.fixture(autouse=True)
def neo4j_http(monkeypatch):
    FakeNeo4jHttp.status = 401
    srv = http.server.HTTPServer(("127.0.0.1", 0), FakeNeo4jHttp)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("NEO4J_HTTP_URL", f"http://127.0.0.1:{srv.server_address[1]}")
    yield FakeNeo4jHttp
    srv.shutdown()


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.state, self.log = tmp / "state.json", tmp / "calls.log"
        wrapper = tmp / "tailscale"
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
        self.bin = wrapper
        self.log.write_text("")

    def env(self, **kw: str) -> dict[str, str]:
        e = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.state.parent),
            "TAILSCALE_BIN": str(self.bin),
            "FAKE_TS_STATE": str(self.state),
            "FAKE_TS_LOG": str(self.log),
        }
        if (
            "NEO4J_HTTP_URL" in os.environ
        ):  # set by the autouse fixture here; other users of Rig do without
            e["NEO4J_HTTP_URL"] = os.environ["NEO4J_HTTP_URL"]
        e.update(kw)
        return e

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(SCRIPT), *args], capture_output=True, text=True, env=self.env(**env), timeout=60
        )

    def config(self) -> dict:
        return json.loads(self.state.read_text() or "{}") if self.state.exists() else {}

    def put(self, cfg: dict) -> None:
        self.state.write_text(json.dumps(cfg))

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines()


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


GOOD = {
    "TCP": {"443": {"HTTPS": True}},
    "Web": {f"{DNS}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8720"}}}},
    "AllowFunnel": {f"{DNS}:443": True},
}


def test_apply_funnels_only_the_public_app_and_serves_the_rest_privately(rig):
    r = rig.run("apply")
    assert r.returncode == 0, r.stderr
    cfg = rig.config()
    assert cfg["AllowFunnel"] == {f"{DNS}:443": True}  # ONLY 443 is funnelled
    assert cfg["Web"][f"{DNS}:443"]["Handlers"] == {"/": {"Proxy": "http://127.0.0.1:8720"}}
    private = cfg["Web"][f"{DNS}:8443"]["Handlers"]
    assert (
        private
        == {  # the hub at the ROOT (the dashboard redirects to absolute paths), brain under /brain
            "/": {"Proxy": "http://127.0.0.1:8700"},
            "/brain": {"Proxy": "http://127.0.0.1:8710"},
        }
    )
    assert "WARN" not in rig.run("check").stdout  # exactly our layout: nothing to warn about
    assert (
        f"https://{DNS}\n" in r.stdout + "\n" and "HUB_PUBLIC_BASE_URL=https://" + DNS in r.stdout
    )
    assert not any("0.0.0.0" in c for c in rig.calls())  # nothing is ever pointed at a wildcard
    assert not any(c.startswith("funnel") and "8443" in c and "off" not in c for c in rig.calls())


def test_apply_is_idempotent_and_check_passes_after(rig):
    assert rig.run("apply").returncode == 0
    first = rig.config()
    assert rig.run("apply").returncode == 0
    assert rig.config() == first
    c = rig.run("check", "--require")
    assert c.returncode == 0 and f"HUB_PUBLIC_BASE_URL=https://{DNS}" in c.stdout


def test_an_old_hub_prefix_mount_is_replaced_by_apply_and_only_warned_about_by_check(rig):
    cfg = json.loads(json.dumps(GOOD))
    cfg["Web"][f"{DNS}:8443"] = {"Handlers": {"/hub": {"Proxy": "http://127.0.0.1:8700"}}}
    cfg["TCP"]["8443"] = {"HTTPS": True}
    rig.put(cfg)
    c = rig.run("check")
    assert (
        c.returncode == 0 and "WARN" in c.stdout and "/hub" in c.stdout
    )  # tailnet-only: a warning
    assert rig.run("apply").returncode == 0
    assert set(rig.config()["Web"][f"{DNS}:8443"]["Handlers"]) == {"/", "/brain"}


def test_off_removes_what_apply_installed(rig):
    rig.run("apply")
    r = rig.run("off")
    assert r.returncode == 0, r.stderr
    assert not rig.config().get("AllowFunnel") and not rig.config().get("Web")
    assert rig.run("check").returncode == 0
    assert rig.run("check", "--require").returncode == 3  # nothing published


def _funnel_good_handler_on(port):
    def mutate(c):
        hp = f"{DNS}:{port}"
        c["AllowFunnel"][hp] = True
        c["Web"][hp] = {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8720"}}}
        c["TCP"][port] = {"HTTPS": True}

    return mutate


@pytest.mark.parametrize(
    "mutate,needle",
    [
        (_funnel_good_handler_on("8443"), "8443"),  # a perfect handler, but on the private port
        (_funnel_good_handler_on("10000"), "10000"),  # ... or on any other funnel port
        (
            lambda c: c["AllowFunnel"].update({f"{DNS}:8443": True}),
            "8443",
        ),  # the private port funnelled
        (
            lambda c: c["AllowFunnel"].update({f"{DNS}:10000": True}),
            "10000",
        ),  # any other funnel port
        (lambda c: c["AllowFunnel"].update({"other.tail1234.ts.net:443": True}), "other.tail1234"),
        (
            lambda c: c["Web"][f"{DNS}:443"]["Handlers"].update(
                {"/hub": {"Proxy": "http://127.0.0.1:8700"}}
            ),
            "/hub",
        ),
        (
            lambda c: c["Web"][f"{DNS}:443"]["Handlers"].update(
                {"/": {"Proxy": "http://127.0.0.1:8700"}}
            ),
            "8720",
        ),  # the PRIVATE app funnelled
        (
            lambda c: c["Web"][f"{DNS}:443"]["Handlers"].update(
                {"/": {"Proxy": "http://127.0.0.1:8710"}}
            ),
            "8720",
        ),  # brain-mcp
        (
            lambda c: c["Web"][f"{DNS}:443"]["Handlers"].update(
                {"/": {"Proxy": "http://0.0.0.0:8720"}}
            ),
            "8720",
        ),
        (
            lambda c: c["Web"][f"{DNS}:443"]["Handlers"].update({"/": {"Path": "/Users/ayman"}}),
            "Path",
        ),  # a directory
        (lambda c: c["TCP"].update({"443": {"TCPForward": "127.0.0.1:22"}}), "TCP forward"),
        (
            lambda c: c.update({"Foreground": {"sess": {"AllowFunnel": {f"{DNS}:8443": True}}}}),
            "foreground",
        ),
    ],
)
def test_check_fails_loudly_on_every_forbidden_exposure(rig, mutate, needle):
    cfg = json.loads(json.dumps(GOOD))
    mutate(cfg)
    rig.put(cfg)
    r = rig.run("check")
    assert r.returncode == 1 and "FAIL" in r.stderr and needle in r.stderr, (r.stdout, r.stderr)
    # positive control: the unmodified good config passes
    rig.put(GOOD)
    assert rig.run("check").returncode == 0


def test_check_accepts_target_spellings_of_the_public_app(rig):
    for spelling in ("http://127.0.0.1:8720", "http://127.0.0.1:8720/", "127.0.0.1:8720"):
        cfg = json.loads(json.dumps(GOOD))
        cfg["Web"][f"{DNS}:443"]["Handlers"]["/"]["Proxy"] = spelling
        rig.put(cfg)
        assert rig.run("check").returncode == 0, spelling


def test_apply_refuses_and_changes_nothing_when_a_violation_is_already_live(rig):
    """Review S1: check first. A foreign funnel / extra path / wrong target stays public while apply
    adds its own handler, so apply must refuse before running any funnel or serve command."""
    for mutate in (
        lambda c: c["AllowFunnel"].update({f"{DNS}:8443": True}),
        lambda c: c["AllowFunnel"].update({f"{DNS}:10000": True}),
        lambda c: c["Web"][f"{DNS}:443"]["Handlers"].update(
            {"/x": {"Proxy": "http://127.0.0.1:8700"}}
        ),
        lambda c: c["Web"][f"{DNS}:443"]["Handlers"].update(
            {"/": {"Proxy": "http://127.0.0.1:8700"}}
        ),
    ):
        cfg = json.loads(json.dumps(GOOD))
        mutate(cfg)
        rig.put(cfg)
        rig.log.write_text("")
        r = rig.run("apply")
        assert r.returncode == 1 and "refusing to apply" in r.stderr and "FAIL" in r.stderr
        assert rig.config() == cfg  # untouched
        assert not any(c.startswith(("funnel", "serve")) and "status" not in c for c in rig.calls())
    # positive control: a clean (or our own) exposure applies fine
    rig.put(GOOD)
    assert rig.run("apply").returncode == 0


def test_the_userspace_wrapper_is_found_and_tailscale_bin_wins(rig, tmp_path):
    """The Mini runs a userspace tailscaled on a custom socket; its CLI is ~/.local/bin/ts."""
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    ts = home / ".local" / "bin" / "ts"
    ts.write_text(rig.bin.read_text())  # the fake, standing in for the socket wrapper
    ts.chmod(0o755)
    env = {k: v for k, v in rig.env().items() if k != "TAILSCALE_BIN"}
    env.update(HOME=str(home), PATH="/usr/bin:/bin")  # no `tailscale` on PATH at all
    r = subprocess.run([str(SCRIPT), "apply"], capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    assert rig.config()["AllowFunnel"] == {f"{DNS}:443": True}
    # TAILSCALE_BIN beats the wrapper: a broken binary there is what runs (and fails closed)
    bad = tmp_path / "tailscale-bad"
    bad.write_text('#!/bin/sh\necho "not json"\n')
    bad.chmod(0o755)
    r = subprocess.run(
        [str(SCRIPT), "check"],
        capture_output=True,
        text=True,
        env={**env, "TAILSCALE_BIN": str(bad)},
        timeout=60,
    )
    assert r.returncode == 1 and "FAIL" in r.stderr


def test_not_installed_and_not_running(rig, tmp_path):
    r = subprocess.run(
        [str(SCRIPT), "check"],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},  # no tailscale anywhere
    )
    assert r.returncode == 0 and "not installed" in r.stdout
    r = subprocess.run(
        [str(SCRIPT), "apply"],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    assert r.returncode == 1 and "not installed" in r.stderr
    stopped = rig.run("apply", FAKE_TS_BACKEND="Stopped")
    assert stopped.returncode == 1 and "Running" in stopped.stderr
    assert not rig.calls() or not any(
        c.startswith(("funnel", "serve")) and "status" not in c for c in rig.calls()
    )


def test_unreadable_json_fails_closed(rig, tmp_path):
    bad = tmp_path / "tailscale-bad"
    bad.write_text('#!/bin/sh\necho "not json"\n')
    bad.chmod(0o755)
    r = rig.run("check", TAILSCALE_BIN=str(bad))
    assert r.returncode == 1 and "FAIL" in r.stderr


# ------------------------------------------------------------------ TASK-039: tailnet-only Neo4j remote access
NEO4J_OK = {
    "TCP": {"7687": {"TCPForward": "127.0.0.1:7687", "TerminateTLS": DNS}},
    "Web": {f"{DNS}:7473": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:7474"}}}},
}


def with_neo4j(cfg: dict | None = None) -> dict:
    out = json.loads(json.dumps(cfg or GOOD))
    ok = json.loads(json.dumps(NEO4J_OK))  # a copy: tests mutate the result
    out["TCP"].update(ok["TCP"])
    out["TCP"]["7473"] = {"HTTPS": True}
    out["Web"].update(ok["Web"])
    return out


def test_apply_publishes_neo4j_browser_and_bolt_tailnet_only(rig):
    r = rig.run("apply")
    assert r.returncode == 0, r.stderr
    cfg = rig.config()
    assert cfg["AllowFunnel"] == {f"{DNS}:443": True}  # still ONLY the public app
    assert cfg["Web"][f"{DNS}:7473"]["Handlers"] == {"/": {"Proxy": "http://127.0.0.1:7474"}}
    assert cfg["TCP"]["7687"] == {"TCPForward": "127.0.0.1:7687", "TerminateTLS": DNS}
    calls = rig.calls()
    assert "serve --bg --yes --tls-terminated-tcp=7687 tcp://127.0.0.1:7687" in calls
    assert "serve --bg --yes --https=7473 http://127.0.0.1:7474" in calls
    assert [c for c in calls if c.startswith("funnel") and "off" not in c] == [
        "funnel --bg --https=443 http://127.0.0.1:8720"
    ]  # never a funnel call for the Neo4j ports
    c = rig.run("check", "--require", "--require-neo4j")
    assert c.returncode == 0 and "WARN" not in c.stdout and "bolt+s://" + DNS in c.stdout
    assert f"https://{DNS}:7473" in r.stdout and f"bolt+s://{DNS}:7687" in r.stdout


def test_apply_no_neo4j_skips_them_and_require_neo4j_then_fails(rig):
    assert rig.run("apply", "--no-neo4j").returncode == 0
    cfg = rig.config()
    assert f"{DNS}:7473" not in cfg["Web"] and "7687" not in cfg["TCP"]
    c = rig.run("check", "--require-neo4j")
    assert c.returncode == 4 and "off" in c.stdout
    assert rig.run("check").returncode == 0  # absent is fine unless required
    assert rig.run("apply", "--bogus").returncode != 0


def test_apply_with_neo4j_is_idempotent_and_off_removes_both(rig):
    assert rig.run("apply").returncode == 0
    first = rig.config()
    assert rig.run("apply").returncode == 0 and rig.config() == first
    r = rig.run("off")
    assert r.returncode == 0, r.stderr
    cfg = rig.config()
    assert f"{DNS}:7473" not in (cfg.get("Web") or {}) and "7687" not in (cfg.get("TCP") or {})
    assert rig.run("check", "--require-neo4j").returncode == 4


@pytest.mark.parametrize("port", ["7473", "7687"])
def test_a_funnelled_neo4j_port_is_a_violation(rig, port):
    cfg = with_neo4j()
    cfg["AllowFunnel"][f"{DNS}:{port}"] = True
    rig.put(cfg)
    c = rig.run("check")
    assert c.returncode == 1 and "Neo4j remote access" in c.stderr and "FUNNELLED" in c.stderr
    rig.put(cfg)  # apply refuses to add anything on top of a live violation
    before = rig.config()
    assert rig.run("apply").returncode != 0 and rig.config() == before


def test_a_funnelled_neo4j_port_inside_a_foreground_session_is_a_violation(rig):
    cfg = with_neo4j()
    cfg["Foreground"] = {
        "sess1": {
            "AllowFunnel": {f"{DNS}:7687": True},
            "TCP": {"7687": {"TCPForward": "127.0.0.1:7687"}},
        }
    }
    rig.put(cfg)
    assert rig.run("check").returncode == 1


def test_foreign_private_neo4j_handlers_are_warned_and_do_not_count_as_published(rig):
    cfg = with_neo4j()
    cfg["TCP"]["7687"] = {"TCPForward": "10.1.2.3:7687", "TerminateTLS": DNS}  # not loopback
    cfg["Web"][f"{DNS}:7473"]["Handlers"]["/admin"] = {"Proxy": "http://127.0.0.1:9999"}
    cfg["TCP"]["9999"] = {"TCPForward": "127.0.0.1:22"}
    rig.put(cfg)
    c = rig.run("check")
    assert (
        c.returncode == 0 and c.stdout.count("WARN") == 3
    )  # tailnet-only: warnings, not violations
    assert "10.1.2.3" in c.stdout and "/admin" in c.stdout and ":9999" in c.stdout
    assert rig.run("check", "--require-neo4j").returncode == 4  # and the exact layout is required


def test_neo4j_ports_never_loosen_the_existing_funnel_rules(rig):
    cfg = with_neo4j()
    cfg["Web"][f"{DNS}:443"]["Handlers"]["/brain"] = {"Proxy": "http://127.0.0.1:8710"}
    rig.put(cfg)
    assert rig.run("check").returncode == 1


# ------------------------------------------------------------------ TASK-039b: auth gate, ssh/vnc forwards
def test_apply_refuses_to_publish_neo4j_when_it_accepts_unauthenticated_requests(rig, neo4j_http):
    neo4j_http.status = 200  # authentication OFF
    before = rig.config()
    r = rig.run("apply")
    assert r.returncode != 0 and "authentication is OFF" in r.stderr
    assert rig.config() == before and not any(
        c.startswith(("funnel", "serve")) and "off" not in c for c in rig.calls()
    )
    assert (
        rig.run("apply", "--no-neo4j").returncode == 0
    )  # the escape hatch skips Neo4j (and the probe)


def test_neo4j_down_skips_publishing_it_with_a_warning_but_does_not_block_the_public_endpoint(rig):
    r = rig.run(
        "apply", NEO4J_HTTP_URL="http://127.0.0.1:1"
    )  # Neo4j unreachable: auth cannot be verified
    assert r.returncode == 0, r.stderr
    assert "could not be checked" in r.stderr
    cfg = rig.config()
    assert cfg["AllowFunnel"] == {f"{DNS}:443": True}  # the public app is up
    assert (
        f"{DNS}:7473" not in cfg["Web"] and "7687" not in cfg["TCP"]
    )  # Neo4j is NOT published unverified
    assert rig.run("check", "--require-neo4j").returncode == 4
    # and an earlier Neo4j publish is left alone (a Neo4j outage must not silently close it)
    assert rig.run("apply").returncode == 0
    assert rig.run("apply", NEO4J_HTTP_URL="http://127.0.0.1:1").returncode == 0
    assert "7687" in rig.config()["TCP"]


def test_check_require_neo4j_also_confirms_auth_but_a_violation_still_wins(rig, neo4j_http):
    assert rig.run("apply").returncode == 0
    assert rig.run("check", "--require-neo4j").returncode == 0
    neo4j_http.status = 200
    assert rig.run("check", "--require-neo4j").returncode == 4  # auth went off after publishing
    assert rig.run("check").returncode == 0  # plain check never touches the network
    cfg = rig.config()
    cfg["AllowFunnel"][f"{DNS}:7473"] = True
    rig.put(cfg)
    assert rig.run("check", "--require-neo4j").returncode == 1  # violation wins over 4


def test_a_tcp_scheme_in_serve_status_is_accepted_for_the_forward_target(rig):
    cfg = with_neo4j()
    cfg["TCP"]["7687"]["TCPForward"] = "tcp://127.0.0.1:7687"  # the shape is only assumed (eng3 S2)
    rig.put(cfg)
    assert rig.run("check", "--require-neo4j").returncode == 0


def test_ssh_and_vnc_are_opt_in_raw_tcp_serve_forwards_never_funnelled(rig):
    assert rig.run("apply").returncode == 0
    assert "22" not in rig.config()["TCP"] and "5900" not in rig.config()["TCP"]  # default OFF
    assert rig.run("check", "--require-ssh").returncode == 5
    r = rig.run("apply", "--ssh", "--vnc")
    assert r.returncode == 0, r.stderr
    cfg = rig.config()
    assert cfg["TCP"]["22"] == {"TCPForward": "127.0.0.1:22"}  # raw forward: no TerminateTLS
    assert cfg["TCP"]["5900"] == {"TCPForward": "127.0.0.1:5900"}
    assert cfg["AllowFunnel"] == {f"{DNS}:443": True}
    calls = rig.calls()
    assert "serve --bg --yes --tcp=22 tcp://127.0.0.1:22" in calls
    assert "serve --bg --yes --tcp=5900 tcp://127.0.0.1:5900" in calls
    assert {c for c in calls if c.startswith("funnel") and "off" not in c} == {
        "funnel --bg --https=443 http://127.0.0.1:8720"
    }
    c = rig.run("check", "--require", "--require-ssh", "--require-vnc", "--require-neo4j")
    assert c.returncode == 0 and "WARN" not in c.stdout  # the intended forwards are "ours"
    assert (
        "ssh :22 ON" in c.stdout
        and "ssh aymanmohammed@" + DNS in r.stdout
        and f"vnc://{DNS}" in r.stdout
    )


def test_apply_is_declarative_it_removes_what_it_was_not_asked_for(rig):
    assert rig.run("apply", "--ssh", "--vnc").returncode == 0
    assert rig.run("apply", "--ssh", "--no-neo4j").returncode == 0
    cfg = rig.config()
    assert "22" in cfg["TCP"] and "5900" not in cfg["TCP"] and "7687" not in cfg["TCP"]
    assert f"{DNS}:7473" not in cfg["Web"]
    assert rig.run("apply").returncode == 0  # plain apply: neo4j on, ssh off
    cfg = rig.config()
    assert "22" not in cfg["TCP"] and "7687" in cfg["TCP"]


@pytest.mark.parametrize("port", ["22", "5900"])
def test_a_funnelled_ssh_or_vnc_port_is_a_violation(rig, port):
    cfg = with_neo4j()
    cfg["TCP"][port] = {"TCPForward": f"127.0.0.1:{port}"}
    cfg["AllowFunnel"][f"{DNS}:{port}"] = True
    rig.put(cfg)
    c = rig.run("check")
    assert c.returncode == 1 and "remote login" in c.stderr and "FUNNELLED" in c.stderr
    before = rig.config()
    assert rig.run("apply", "--ssh", "--vnc").returncode != 0 and rig.config() == before


def test_other_tcp_forwards_are_still_only_warned_about_and_wrong_targets_do_not_count(rig):
    cfg = with_neo4j()
    cfg["TCP"]["22"] = {"TCPForward": "10.9.9.9:22"}  # not loopback
    cfg["TCP"]["2222"] = {"TCPForward": "127.0.0.1:22"}
    rig.put(cfg)
    c = rig.run("check")
    assert c.returncode == 0 and c.stdout.count("WARN") == 2
    assert rig.run("check", "--require-ssh").returncode == 5


def test_off_removes_ssh_and_vnc_and_reports_a_forward_that_would_not_go(rig):
    assert rig.run("apply", "--ssh", "--vnc").returncode == 0
    r = rig.run("off")
    assert r.returncode == 0, r.stderr
    cfg = rig.config()
    assert not (cfg.get("TCP") or {}).keys() & {"22", "5900", "7687"}
    # a CLI that cannot remove a forward: off must say so and fail, not print "not present"
    assert rig.run("apply", "--ssh").returncode == 0
    stuck = rig.state.parent / "stuck-ts"
    stuck.write_text(
        f'#!/bin/sh\ncase "$*" in *"--tcp=22 off"*) echo refused >&2; exit 1;; esac\nexec "{rig.bin}" "$@"\n'
    )
    stuck.chmod(0o755)
    r = rig.run("off", TAILSCALE_BIN=str(stuck))
    assert r.returncode == 1 and "STILL published" in r.stderr and "refused" in r.stderr


# ------------------------------------------------------------------ TASK-039c (eng2 S1-S4)
def test_f1_tcp_scheme_is_only_tolerated_for_tcp_forwards_not_for_the_public_handler(rig):
    cfg = json.loads(json.dumps(GOOD))
    cfg["Web"][f"{DNS}:443"]["Handlers"]["/"]["Proxy"] = (
        "tcp://127.0.0.1:8720"  # a spelling the rule does not know
    )
    rig.put(cfg)
    c = rig.run("check")
    assert c.returncode == 1 and "only a proxy to http://127.0.0.1:8720" in c.stderr


SSH_VIA_FORWARD = {"SSH_CONNECTION": "127.0.0.1 51234 127.0.0.1 22"}


def test_s2_a_bare_apply_does_not_cut_the_ssh_session_it_runs_in(rig):
    assert rig.run("apply", "--ssh").returncode == 0
    before = rig.config()
    n = len(rig.calls())
    r = rig.run("apply", **SSH_VIA_FORWARD)
    assert r.returncode != 0 and "came IN through it" in r.stderr and rig.config() == before
    assert (
        len(rig.calls()) == n + 2
    )  # only the two read-only snapshots (status, serve status): nothing changed
    assert (
        rig.run("apply", "--ssh", **SSH_VIA_FORWARD).returncode == 0
    )  # the production form is fine
    r = rig.run("apply", "--force", **SSH_VIA_FORWARD)
    assert r.returncode == 0 and "22" not in rig.config()["TCP"]  # --force overrides
    assert rig.run("apply", "--ssh").returncode == 0
    r = rig.run(
        "apply", SSH_CONNECTION="100.64.0.7 51234 100.64.0.1 22"
    )  # a real tailnet peer: it is not via loopback
    assert r.returncode == 0 and "22" not in rig.config()["TCP"]


def test_n2_unreadable_serve_status_never_removes_private_forwards_blindly(rig):
    assert rig.run("apply", "--ssh", "--vnc").returncode == 0
    junk = rig.state.parent / "junk-ts"
    junk.write_text(
        f'#!/bin/sh\ncase "$*" in *"serve status"*) echo "not json";; *) exec "{rig.bin}" "$@";; esac\n'
    )
    junk.chmod(0o755)
    n = len(rig.calls())
    for cmd in ("apply", "off"):
        r = rig.run(cmd, TAILSCALE_BIN=str(junk))
        assert r.returncode != 0, cmd
    private = ("--tcp=", "--tls-terminated-tcp", "--https=7473")
    assert not any(
        " off" in c and any(x in c for x in private) for c in rig.calls()[n:]
    )  # no blind removal
    assert {"22", "5900"} <= set(rig.config()["TCP"])


def test_n3_ssh_warns_loudly_about_acls_and_password_login(rig):
    pw = rig.state.parent / "sshd-pw"
    pw.write_text(
        "#!/bin/sh\necho 'passwordauthentication yes'\necho 'kbdinteractiveauthentication yes'\necho 'pubkeyauthentication yes'\n"
    )
    pw.chmod(0o755)
    r = rig.run("apply", "--ssh", "--vnc", SSHD_BIN=str(pw))
    assert r.returncode == 0  # the script never edits sshd config and does not block on it
    assert (
        "EVERY tailnet node" in r.stderr
        and "ssh :22" in r.stderr
        and "screen sharing :5900" in r.stderr
    )
    assert "sshd is not key-only" in r.stderr and "password login" in r.stderr
    key = rig.state.parent / "sshd-key"
    key.write_text(
        "#!/bin/sh\necho 'passwordauthentication no'\necho 'kbdinteractiveauthentication no'\n"
    )
    key.chmod(0o755)
    r = rig.run("apply", "--ssh", SSHD_BIN=str(key))
    assert "sshd is not key-only" not in r.stderr and "sshd is key-only" in r.stdout + r.stderr
    gone = rig.run("apply", "--ssh", SSHD_BIN=str(rig.state.parent / "no-such-sshd"))
    assert (
        gone.returncode == 0 and "could not be read" in gone.stderr + gone.stdout
    )  # unknown is warned, not assumed safe
    assert "EVERY tailnet node" not in rig.run("apply").stderr  # no ssh/vnc, no warning


def test_ports_subcommand_reports_what_is_published(rig):
    assert rig.run("ports").stdout.strip() == "neo4j=off ssh=off vnc=off"
    assert rig.run("apply", "--ssh").returncode == 0
    assert rig.run("ports").stdout.strip() == "neo4j=on ssh=on vnc=off"
