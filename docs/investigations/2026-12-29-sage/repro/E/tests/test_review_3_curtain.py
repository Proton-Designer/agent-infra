"""Reviewer 3, item 14: the proposed canLift() (checked every 3 s, false = lift) beside the existing 5 s watchdog that revives a tap macOS switched off for slowness."""
import pytest
from tests.test_repro_E_curtain import curtain, EVENT  # noqa: F401

HEAL = "local new = hs.eventtap.new; hs.eventtap.new = function(a, fn) local t = new(a, fn); t.start = function() fake.tap_ok = true end; return t end"

@pytest.fixture
def healing(curtain):  # noqa: F811
    curtain.lua.execute(HEAL); curtain.m.start(); curtain.m.on("manual"); return curtain

def dead_at(c, retry):
    """macOS disables the tap at every possible second; the rule runs with the module's own timers."""
    lifted = 0
    for s in range(15):
        c.fake.tap_ok = True
        c.m.on("manual"); c.tick(s); c.fake.tap_ok = False
        for _ in range(6):
            c.tick(1)
            if c.fake.now % 3 == 0 and not c.fake.tap_ok:
                if retry: c.fake.tap_ok = True; continue   # tap:start() first, then look again
                c.m.off("cannot_lift"); lifted += 1; break
    return lifted

def test_today_a_short_tap_loss_heals_and_the_cover_stays(healing):
    healing.fake.tap_ok = False; healing.tick(5); assert healing.fake.tap_ok and healing.m.active

def test_the_proposed_rule_does_not_uncover_on_a_loss_the_watchdog_heals(healing):
    assert dead_at(healing, retry=False) == 0

def test_restart_the_tap_first_then_judge(healing):
    assert dead_at(healing, retry=True) == 0
