"""Item 14 variants: is there ANY state where the cover is up and the passphrase cannot lift it? Each test asserts the safe behaviour."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from tests.mac_control.test_curtain import ROOT, Curtain

KEYS = {"s": 1, "o": 31, "p": 35, "e": 14, "n": 45}
EVENT = r"""
fake.tap_ok = true
hs.eventtap.new = function(_, fn) fake.onEvent = fn
  return { start = function() end, isEnabled = function() return fake.tap_ok end } end
function press(ch, code) return fake.onEvent({
  getProperty = function() return 0 end, getType = function() return 10 end,
  getKeyCode = function() return code end, getFlags = function() return {} end,
  getCharacters = function() return ch end }) end
"""


@pytest.fixture
def curtain(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    c = Curtain(tmp_path)
    c.lua.execute(EVENT)
    c.m.start()
    c.press = c.lua.eval("press")
    return c


def type_(c, chars):
    for ch, code in zip(chars, KEYS.values(), strict=False):
        if c.fake.tap_ok:
            c.press(ch, code)


def test_control_the_passphrase_lifts_it(curtain):
    curtain.m.on("manual")
    for ch in "open":
        curtain.press(ch, KEYS[ch])
    assert not curtain.m.active


def test_does_not_arm_when_the_event_tap_is_dead(curtain):
    """Accessibility revoked or never granted: no key reaches the curtain, no key is blocked."""
    curtain.fake.tap_ok = False
    curtain.m.on("manual")
    assert not curtain.m.active


def test_lifts_when_the_event_tap_dies_under_it(curtain):
    curtain.m.on("manual")
    curtain.fake.tap_ok = False
    curtain.tick(600)
    assert not curtain.m.active


@pytest.mark.parametrize(
    "typed", ["OPEN", ("خ", "ح", "ث", "ى")], ids=["caps-lock", "arabic-layout"]
)
def test_the_same_keys_lift_it_whatever_the_layout_or_caps_lock(curtain, typed):
    curtain.m.on("manual")
    for ch, key in zip(typed, "open", strict=True):
        curtain.press(ch, KEYS[key])
    curtain.tick(600)
    assert not curtain.m.active


def test_one_failed_ioreg_call_does_not_end_the_secure_input_watch(curtain):
    """hs.timer.doEvery stops a timer for good when its callback errors (Hammerspoon docs, continueOnError defaults to false)."""
    curtain.m.on("manual")
    curtain.lua.execute("""
      fake.fail = true; local real = hs.execute
      hs.execute = function(c) if fake.fail then error("popen: Cannot allocate memory") end return real(c) end
    """)
    curtain.secure(True)
    alive = True
    for _ in range(100):  # Hammerspoon's rule, by hand
        if alive:
            try:
                curtain.fake.timers[3]()
            except Exception:  # noqa: BLE001
                alive = False
        curtain.fake.fail = False  # the shortage lasted one call
    assert not curtain.m.active


def test_an_app_that_never_lets_go_of_secure_input_is_told_to_someone(curtain):
    """The other side of the fix: the Mini stays uncovered as long as the app holds it. Is anything raised outside the state file?"""
    curtain.secure(True)
    curtain.tick(9 * 3600)
    src = (ROOT / "curtain.lua").read_text() + (ROOT / "curtain").read_text()
    assert not curtain.m.active  # uncovered for nine hours
    assert "uncovered" in src or "notify" in src or "8700" in src


def cli(tmp_path, body, cmd):
    d = tmp_path / ".config" / "agent-infra"
    d.mkdir(parents=True)
    f = d / "curtain-state.json"
    f.write_text(json.dumps(body, separators=(",", ":")))
    os.utime(f, (1, 1))  # written in 1970: whoever writes it every 15 s is gone
    return subprocess.run(
        ["bash", str(ROOT / "curtain"), cmd],
        env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
    )


def test_cli_off_fails_loudly_when_nothing_lifted(tmp_path):
    r = cli(tmp_path, {"active": True, "secure_input": False}, "off")
    assert r.returncode != 0, r.stdout


def test_cli_status_says_the_state_is_stale(tmp_path):
    r = cli(tmp_path, {"active": True, "secure_input": False}, "status")
    assert "stale" in (r.stdout + r.stderr).lower() or r.returncode != 0, r.stdout
