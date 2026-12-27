"""curtain.lua against a fake Hammerspoon: arming and lifting with Secure Input on or off.

The real module runs in Lua 5.4 (lupa). Only `hs`, the clock and the Secure Input source are fake.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from lupa.lua54 import LuaRuntime

ROOT = Path(__file__).resolve().parents[2] / "mac-control" / "curtain"

FAKE_HS = r"""
fake = { now = 1000000, secure = false, pid = nil, ioreg_calls = 0, timers = {}, canvases = 0 }
local realdate = os.date
os.time = function() return fake.now end
local function nothing() end
local function obj() local o = {}; return setmetatable(o, { __index = function() return function() return o end end }) end
hs = {
  logger = { new = function() return { i = nothing, w = nothing, e = nothing } end },
  eventtap = {
    event = { types = { keyDown = 10, mouseMoved = 5 },
              properties = { eventSourceUnixProcessID = 1, keyboardEventAutorepeat = 2, eventSourceStateID = 3 } },
    isSecureInputEnabled = function() return fake.secure end,
    new = function(_, fn) fake.onEvent = fn
      return { start = nothing, isEnabled = function() return true end } end,
  },
  timer = {
    doEvery = function(s, fn) fake.timers[s] = fn; return {} end,
    doAfter = nothing,
  },
  canvas = { windowLevels = { screenSaver = 1000 }, new = function()
    fake.canvases = fake.canvases + 1
    local c = obj()
    c.delete = function() fake.canvases = fake.canvases - 1 end
    return c
  end },
  screen = { allScreens = function() return { { fullFrame = function() return {} end } } end,
             watcher = { new = obj } },
  pathwatcher = { new = function(_, fn) fake.onCommand = fn; return obj() end },
  caffeinate = { set = nothing },
  fs = { mkdir = nothing },
  alert = { show = nothing },
  keycodes = { map = { x = 7, delete = 51 } },
  hash = { SHA256 = function(s) return "h:" .. s end },
  application = { applicationForPID = function(pid)
    if pid ~= 61722 then return nil end
    return { name = function() return "Microsoft Edge" end, bundleID = function() return "edge" end }
  end },
  execute = function(cmd)
    if cmd:find("ioreg", 1, true) then
      fake.ioreg_calls = fake.ioreg_calls + 1
      if fake.pid then return '"IOConsoleUsers" = ({"kCGSSessionSecureInputPID"=' .. fake.pid .. '})' end
    end
    return ""
  end,
}
"""


class Curtain:
    def __init__(self, home: Path) -> None:
        self.state_dir = home / ".config" / "agent-infra"
        self.state_dir.mkdir(parents=True)
        (self.state_dir / "curtain-secret.json").write_text(
            json.dumps({"salt": "s", "hash": "h:sopen", "len": 4})
        )
        self.lua = LuaRuntime(unpack_returned_tuples=True)
        self.lua.execute(FAKE_HS)
        g: Any = self.lua.globals()
        g.hs.json = self.lua.table_from(
            {
                "encode": lambda t: json.dumps(dict(t), separators=(",", ":")),
                "decode": lambda s: self.lua.table_from(json.loads(s)),
            }
        )
        g.package.path = f"{ROOT}/?.lua;" + g.package.path
        self.fake = g.fake
        self.m: Any = self.lua.eval('(require("curtain"))')  # require also returns the path
        self.m.start()

    def secure(self, on: bool, pid: int | None = 61722) -> None:
        self.fake.secure = on
        self.fake.pid = pid if on else None

    def tick(self, seconds: int) -> None:
        """Advance the clock second by second, firing the module's own timers."""
        for _ in range(seconds):
            self.fake.now += 1
            for every, fn in dict(self.fake.timers).items():
                if self.fake.now % every == 0:
                    fn()

    def state(self) -> dict:
        return json.loads((self.state_dir / "curtain-state.json").read_text())


@pytest.fixture
def curtain(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return Curtain(tmp_path)


def test_arms_when_idle_and_secure_input_is_off(curtain):
    curtain.tick(320)
    assert curtain.m.active
    assert curtain.fake.canvases == 1
    assert curtain.state()["secure_input"] is False
    assert curtain.fake.ioreg_calls == 0  # the holder is only looked up while it is on


@pytest.mark.parametrize("reason", ["manual", "remote", "boot", "idle"])
def test_refuses_to_arm_while_secure_input_is_on_and_names_the_holder(curtain, reason):
    curtain.secure(True)
    assert curtain.m.on(reason) == "refused: secure input held by Microsoft Edge, pid 61722"
    assert not curtain.m.active and curtain.fake.canvases == 0
    state = curtain.state()
    assert state["secure_input"] is True
    assert state["secure_input_pid"] == 61722
    assert state["secure_input_app"] == "Microsoft Edge"


def test_idle_does_not_arm_while_held_and_counts_from_its_release(curtain):
    curtain.secure(True)
    curtain.tick(3600)
    assert not curtain.m.active
    curtain.secure(False)
    curtain.tick(290)
    assert not curtain.m.active  # their typing was unseen: the countdown starts at the release
    curtain.tick(30)
    assert curtain.m.active


def test_a_curtain_that_is_up_lifts_within_a_few_seconds_and_rearms_later(curtain):
    curtain.m.on("manual")
    curtain.secure(True)
    curtain.tick(3)
    assert not curtain.m.active and curtain.fake.canvases == 0
    assert curtain.state()["reason"] == "secure_input"
    assert curtain.state()["secure_input_app"] == "Microsoft Edge"
    curtain.secure(False)
    curtain.tick(320)
    assert curtain.m.active
    assert curtain.state()["secure_input"] is False
    assert "secure_input_pid" not in curtain.state() or curtain.state()["secure_input_pid"] is None


def test_an_unknown_holder_still_counts(curtain):
    curtain.secure(True, pid=None)
    assert curtain.m.on("manual") == "refused: secure input held by unknown app"
    assert curtain.m.status().count('"secure_input":true') == 1


def test_no_passphrase_is_still_refused_first(curtain):
    (curtain.state_dir / "curtain-secret.json").unlink()
    assert curtain.m.on("manual") == "refused: no passphrase set"


@pytest.mark.parametrize("held", [True, False])
def test_cli_on_says_why_it_did_not_come_down(tmp_path, held):
    state = tmp_path / ".config" / "agent-infra"
    state.mkdir(parents=True)
    body = json.dumps({"active": not held, "secure_input": held}, separators=(",", ":"))
    (state / "curtain-state.json").write_text(body)
    r = subprocess.run(
        ["bash", str(ROOT / "curtain"), "on"],
        env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
    )
    assert r.returncode == (1 if held else 0)
    assert ("Secure Input" in r.stderr) is held
