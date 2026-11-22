"""scripts/tailscale-expose.sh against a fake `tailscale` (never touches a real tailnet): what apply
installs, idempotence, and `check` failing loudly on every exposure ADR 0010 forbids."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "tailscale-expose.sh"
FAKE = Path(__file__).with_name("fake_tailscale.py")
DNS = "mini.tail1234.ts.net"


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
        e.update(kw)
        return e

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(SCRIPT), *args], capture_output=True, text=True, env=self.env(**env), timeout=60
        )

    def config(self) -> dict:
        return json.loads(self.state.read_text() or "{}")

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
    out["TCP"].update(NEO4J_OK["TCP"])
    out["TCP"]["7473"] = {"HTTPS": True}
    out["Web"].update(NEO4J_OK["Web"])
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
