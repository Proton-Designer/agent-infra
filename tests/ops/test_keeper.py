"""The keeper's judgement (ops/keeper.py): single cases, then simulated days whose limits are counted here on their own."""

from __future__ import annotations

import ast
import os
import random
from pathlib import Path
from typing import Any

import pytest

from ops import keeper as kp
from ops.keeper import Answer, World, decide
from ops.keeper_table import TABLE

ALL = frozenset(s.name for s in TABLE)
ROWS = {s.name: s for s in TABLE}
T0 = 1_800_000_000.0
OK = Answer(ok=True, pid=100)
SILENT = Answer(pid=100)
LOOP = Answer(fault="loop", pid=100)
GONE = Answer(loaded=False)


class Mini:
    """One run a minute; `is_` sets what the named services answer (all others are well)."""

    def __init__(self, **world):
        self.now, self.state, self.world = T0, {"at": T0 - 60}, {"on": ALL, **world}
        self.steps, self.notes, self.say, self.is_ = [], [], [], {}

    def run(self, looks=1, every=60, **world):
        for _ in range(looks):
            answers = {s.name: OK for s in TABLE} | self.is_
            d = decide(TABLE, self.state, answers, World(now=self.now, **{**self.world, **world}))
            self.state: Any = d.state
            self.steps += [(d.step.service, d.step.do)] if d.step else []
            self.notes += d.notes
            self.say += [text for _, text in d.say]
            self.now += every
        return self.steps


def test_a_frozen_hub_is_asked_to_stop_after_three_looks_and_killed_if_it_stays():
    m = Mini()
    m.is_ = {"hub": SILENT}
    assert m.run(2) == []
    assert m.run() == [("hub", "term")]
    assert m.run() == [("hub", "term"), ("hub", "kill")]
    m.is_ = {"hub": Answer(ok=True, pid=200)}
    m.run(32)
    assert len(m.steps) == 2 and m.notes[-1]["held"] is True and m.say == []


def test_a_new_process_gets_its_time_to_start_and_no_kill():
    m = Mini()
    m.is_ = {"hub": SILENT}
    m.run(3)
    m.is_ = {"hub": Answer(pid=200)}
    assert m.run(2) == [("hub", "term")]


def test_a_process_whose_number_is_not_known_is_never_killed():
    m = Mini()
    m.is_ = {"hub": Answer(pid=0)}
    m.run(60)
    assert m.steps and all(do == "term" for _, do in m.steps)


@pytest.mark.parametrize("looks", [1, 2])
def test_what_heals_by_itself_is_not_touched(looks):
    m = Mini()
    for _ in range(50):
        m.is_ = {"hub": SILENT}
        m.run(looks)
        m.is_ = {}
        m.run()
    assert m.steps == [] and m.notes == []


def test_neo4j_gets_ninety_seconds():
    m = Mini()
    m.is_ = {"neo4j": SILENT}
    m.run(5)
    assert m.steps == [("neo4j", "term")]
    assert len(m.run()) == 1  # 60 s
    assert m.run()[-1] == ("neo4j", "kill")  # 120 s


def test_the_root_first_and_the_others_left_alone():
    m = Mini()
    m.is_ = {"neo4j": SILENT, "brain-mcp": SILENT, "brain-indexer": SILENT}
    m.run(120)
    assert {s for s, _ in m.steps} == {"neo4j"}
    m.is_ = {"brain-mcp": SILENT}  # the root is well again, this one is not
    m.steps.clear()
    assert m.run(3) == []
    m.run(3)
    assert m.steps[0] == ("brain-mcp", "term")


def test_one_repair_at_a_time():
    m = Mini()
    m.is_ = {"hub": SILENT, "ollama": SILENT, "brain-indexer": SILENT}
    m.run(3)
    m.is_["hub"] = Answer(pid=200)
    m.run(2)
    assert m.steps == [("hub", "term")]  # the indexer is due as well, and waits
    m.is_["hub"] = Answer(ok=True, pid=200)
    m.run()
    assert m.steps[-1] == ("brain-indexer", "term")


def test_a_repair_that_does_not_hold_twice_is_given_up_with_one_message():
    m = Mini()
    for _ in range(40):  # well for 3 minutes after each start, then frozen
        m.is_ = {"hub": SILENT}
        before = len(m.steps)
        for _ in range(8):
            m.run()
            if len(m.steps) > before:
                break
        m.is_ = {"hub": OK}
        m.run(3)
    assert m.steps == [("hub", "term")] * 2
    assert len(m.say) == 1 and "every 6 hours" in m.say[0] and m.say[0].startswith("The hub")


def test_given_up_tries_again_quietly_every_six_hours():
    m = Mini()
    m.is_ = {"brain-indexer": SILENT}
    m.run(24 * 60)
    terms = [s for s in m.steps if s[1] == "term"]
    assert len(terms) == 2 + 3 and len(m.say) == 1
    m.is_ = {}
    m.run(40)  # well again, and it holds: the next fault is a new one
    m.is_ = {"brain-indexer": SILENT}
    m.run(24 * 60)
    assert len(m.say) == 2


def test_an_ended_loop_counts_though_the_hub_answers_and_though_the_mini_is_slow():
    m = Mini(load=9.0)
    m.is_ = {"hub": LOOP}
    assert m.run(4) == []
    assert m.run() == [("hub", "term")]


def test_a_loop_that_no_restart_brings_back_is_told_once_and_the_hub_left_running():
    m = Mini()
    m.is_ = {"hub": LOOP}
    m.run(30 * 60)
    assert m.steps.count(("hub", "term")) == 2
    assert len(m.say) == 1 and "I leave it running" in m.say[0]
    m.steps.clear()
    m.is_ = {
        "hub": LOOP,
        "brain-mcp": SILENT,
    }  # the hub answers: what needs it is still looked after
    m.run(5)
    assert m.steps == [("brain-mcp", "term")]
    m.steps.clear()
    m.is_ = {"hub": SILENT}  # a hub that then freezes is a new fault, not one that was given up
    m.run(4)
    assert ("hub", "term") in m.steps


def test_a_hub_that_freezes_minutes_after_its_loop_was_given_up_is_restarted_at_once():
    m = Mini()
    m.is_ = {"hub": LOOP}
    m.run(30)
    assert m.steps == [("hub", "term"), ("hub", "kill")] * 2 and len(m.say) == 1
    m.steps.clear()
    m.is_ = {"hub": SILENT}
    m.run(4)
    assert m.steps[0] == ("hub", "term") and len(m.say) == 1


def test_a_new_process_has_its_own_time_to_be_silent():
    m = Mini()
    m.is_ = {"hub": SILENT}
    m.run(2)
    m.is_ = {"hub": Answer(pid=200)}  # it died by itself and launchd started it again
    assert m.run(2) == []
    assert m.run() == [("hub", "term")]


def test_given_up_as_frozen_it_is_still_loaded_when_switched_off_and_forgotten():
    m = Mini()
    m.is_ = {"hub": SILENT}
    m.run(60)
    m.steps.clear()
    m.is_ = {"hub": GONE}
    m.run(2)
    assert m.steps == [("hub", "load")] and len(m.say) == 1


@pytest.mark.parametrize("busy", [{"load": 3.5}, {"danger": True}])
def test_slow_is_not_silent_for_fifteen_minutes(busy):
    m = Mini(**busy)
    m.is_ = {"hub": SILENT}
    assert m.run(17) == []
    assert m.run() == [("hub", "term")]


@pytest.mark.parametrize("why", [{"deploying": True}, {"paused": True}, {"boot_age": 599.0}])
def test_nothing_meanwhile_and_the_counting_starts_again(why):
    m = Mini()
    m.is_ = {"hub": SILENT, "brain-mcp": GONE}
    m.run(1)
    m.run(30, **why)
    assert m.steps == [] and m.state["quiet"]
    m.run(1)
    assert m.steps == []
    m.run(1)
    assert m.steps == [("brain-mcp", "load")]


def test_nothing_right_after_the_mac_slept():
    m = Mini()
    m.is_ = {"hub": SILENT}
    m.run(2)
    m.now += 3600
    assert m.run(3) == []
    assert m.run() == [("hub", "term")]


def test_not_loaded_without_a_note_is_loaded_and_given_up_after_three():
    m = Mini()
    m.is_ = {"brain-mcp": GONE}
    assert m.run() == []
    m.run(60)
    assert m.steps == [("brain-mcp", "load")] * 3
    assert len(m.say) == 1 and "switched off and does not start" in m.say[0]


def test_what_is_off_on_purpose_or_not_installed_or_not_ours_stays_off():
    m = Mini(off=frozenset({"hub"}))
    m.is_ = {"hub": GONE, "brain-indexer": Answer(loaded=False, installed=False), "ollama": GONE}
    m.run(300)
    assert m.steps == [] and m.say == []


def test_no_answer_from_launchctl_is_no_reason():
    m = Mini()
    m.is_ = {"hub": Answer(loaded=None)}
    assert m.run(100) == []


def test_practice_says_it_once_and_does_nothing():
    m = Mini(on=frozenset())
    m.is_ = {"hub": SILENT, "brain-mcp": GONE}
    m.run(600)
    assert m.steps == [] and m.say == []
    assert [(n["service"], n["did"]) for n in m.notes] == [
        ("brain-mcp", "would load it"),
        ("hub", "would restart it"),
    ]


@pytest.mark.parametrize(
    "bad",
    [None, [], "x", {"services": 5}, {"at": T0 - 60, "services": {"hub": {"phase": "x", "bad": "y", "restarts": 7}}},
     {"at": T0 - 60, "services": {"hub": {"restarts": [T0 + 9e6, None, True], "since": float("nan"), "bad": float("inf")}}}],
)  # fmt: skip
def test_a_damaged_memory_is_a_clean_start(bad):
    m = Mini()
    m.state = bad
    m.is_ = {"hub": SILENT}
    assert m.run(2) == []
    m.run(3)
    assert m.steps[0] == ("hub", "term")


def test_the_memory_given_in_is_not_changed():
    m = Mini()
    m.is_ = {"hub": SILENT}
    m.run(2)
    before = repr(m.state)
    decide(TABLE, m.state, {"hub": SILENT}, World(now=m.now, on=ALL))
    assert repr(m.state) == before


@pytest.mark.guard
def test_it_is_written_for_the_oldest_python_it_may_meet():
    for name in ("keeper", "keeper_table"):
        ast.parse(Path(kp.__file__).with_name(f"{name}.py").read_text(), feature_version=(3, 9))


# ------------------------------------------------------------------------------------------------------- simulated days


class Thing:
    """A service with a hidden truth; `decide` only sees what it answers."""

    def __init__(self, rng, row):
        self.rng, self.row = rng, row
        self.pid, self.fault, self.until, self.ready, self.loaded, self.by_hand = (
            100,
            "",
            0,
            0,
            True,
            False,
        )

    def breaks(self, now):
        kinds = ["frozen", "frozen", "hard", "loop", "blip", "broken"]
        # a job that is never loaded by the keeper would stay away for the rest of the day
        self.fault = self.rng.choice(kinds + ["unloaded"] * self.row.loads)
        self.until = now + self.rng.choice([60, 120]) if self.fault == "blip" else 0
        if self.fault == "unloaded":
            self.loaded = False

    def passes(self, now):
        if self.until and now >= self.until:
            self.fault, self.until = "", 0

    def answer(self, now):
        if not self.loaded:
            return Answer(loaded=False)
        starting = now < self.ready
        if self.fault == "loop" and not starting:
            return Answer(fault="loop", pid=self.pid)
        return Answer(ok=not self.fault and not starting, pid=self.pid)

    def take(self, do, now):
        if do == "load":
            self.loaded = True
        elif self.fault == "hard" and do == "term":
            return
        self.pid, self.ready = self.pid + 1, now + 50
        if self.fault != "broken":
            self.fault = ""


def simulate(seed, minutes=1440):
    """Returns the steps [(minute, service, do)] and how long each fault that can be repaired was there without an excuse."""
    rng = random.Random(seed)
    things = {s.name: Thing(rng, s) for s in TABLE}
    state, now, steps, sick, worst = {"at": T0 - 60}, T0, [], dict.fromkeys(ALL, 0), 0
    calm_at, deploy, pause, busy, boot = 0, 0, 0, 0, -DAY_MIN
    for minute in range(minutes):
        now += 60
        if rng.random() < 0.001:
            now += rng.choice([400, 7200])  # the Mac slept
            calm_at = minute + 1
        deploy = minute + 5 if rng.random() < 0.003 else deploy
        pause = minute + 90 if rng.random() < 0.0007 else pause
        busy = minute + 25 if rng.random() < 0.002 else busy
        boot = minute if rng.random() < 0.0007 else boot
        for t in things.values():
            if not t.fault and rng.random() < 0.004:
                t.breaks(now)
            elif t.fault == "broken" and rng.random() < 0.003:
                t.fault = ""  # somebody mended it
            t.passes(now)
        world = World(
            now=now, boot_age=(minute - boot) * 60.0, load=5.0 if minute < busy else 1.0, deploying=minute < deploy,
            paused=minute < pause, on=ALL,
        )  # fmt: skip
        d = decide(TABLE, state, {n: t.answer(now) for n, t in things.items()}, world)
        quiet = world.deploying or world.paused or world.boot_age < 600 or calm_at == minute + 1
        if d.step:
            s = d.step
            assert not quiet, (seed, minute, s)
            t = things[s.service]
            assert t.fault or not t.loaded or now < t.ready, (seed, minute, s, "it was well")
            assert t.fault != "blip", (seed, minute, s, "it heals by itself")
            if s.do != "load":
                needs = [things[n] for n in ROWS[s.service].needs]
                assert all(n.loaded and n.fault in ("", "loop") for n in needs), (
                    seed,
                    minute,
                    s,
                    "root",
                )
            if s.do == "kill":
                assert s.pid == t.pid and steps[-1][1:] in (
                    (s.service, "term"),
                    (s.service, "loop"),
                ), (seed, minute, s)
            kind = "loop" if s.do == "term" and t.answer(now).fault == "loop" else s.do
            steps.append((now, s.service, kind))
            t.take(s.do, now)
        state = d.state
        for (
            n,
            t,
        ) in (
            things.items()
        ):  # how long something that a repair would mend waits while nothing excuses it
            alone = not any(
                o.fault or not o.loaded or now < o.ready for o in things.values() if o is not t
            )
            fair = (
                t.fault in ("frozen", "hard", "loop", "unloaded")
                and alone
                and not quiet
                and minute >= busy
            )
            sick[n] = sick[n] + 1 if fair and state["services"][n]["phase"] != "given_up" else 0
            worst = max(worst, sick[n])
    return steps, worst


DAY_MIN = 1440


@pytest.mark.parametrize("part", range(4))
def test_simulated_days_keep_every_limit(part):
    days = int(os.environ.get("KEEPER_DAYS", "40"))
    total = 0
    for seed in range(part * days, (part + 1) * days):
        steps, worst = simulate(seed)
        total += len(steps)
        assert worst <= 14, (seed, worst)
        for name in ALL:
            for do, an_hour, a_day in (("term", 2, 4), ("loop", 2, 4), ("load", 3, 4)):
                at = [t for t, s, d in steps if s == name and d == do]
                for t in at:
                    assert sum(t - 3600 < x <= t for x in at) <= an_hour, (seed, name, do)
                    # given up: a quiet try every 6 hours comes on top
                    assert sum(t - 86400 < x <= t for x in at) <= a_day + 3, (seed, name, do)
    assert total > days  # the days were not empty


# ------------------------------------------------------------------- phase 5: a loop that stalls, a database held elsewhere


def _stalled(*parts: str) -> Answer:
    return Answer(fault="loop", pid=100, late=parts, what=f"its loop `{parts[0]}` is late")


HELD = Answer(ok=True, pid=100, tell="Another program holds the hub's database.")


def _hub(m: Mini) -> dict:
    state: dict = m.state
    return state["services"]["hub"]


def test_the_same_late_part_for_five_looks_restarts_the_hub_and_another_starts_the_count_again():
    m = Mini()
    m.is_ = {"hub": _stalled("rules")}
    assert m.run(4) == []
    m.is_ = {"hub": _stalled("reminders")}
    assert m.run(4) == []
    assert m.run() == [("hub", "term")]
    assert m.notes[-1]["what"] == "its loop `reminders` is late"


def test_a_part_that_stays_late_counts_on_when_others_join_it():
    m = Mini()
    m.is_ = {"hub": _stalled("rules")}
    m.run(3)
    m.is_ = {"hub": _stalled("doorbells", "rules")}
    assert m.run(2) == [("hub", "term")]


def test_a_loop_that_is_late_on_an_overloaded_mini_is_waited_for():
    m = Mini(load=9.0)
    m.is_ = {"hub": _stalled("rules")}
    assert m.run(19) == []  # 15 minutes of "slow is not silent", then its five looks
    assert m.run() == [("hub", "term")]


def test_a_database_held_by_another_program_is_said_once_and_nothing_is_restarted():
    m = Mini()
    m.is_ = {"hub": HELD}
    assert m.run(30) == [] and m.say == [HELD.tell]
    assert [n["did"] for n in m.notes] == ["said so"]
    assert _hub(m)["blocked"] is True  # the run keeps the sentence while it is
    m.is_ = {
        "hub": _stalled("database writes")
    }  # let go, and still stuck: the hub's own connection
    assert m.run(5) == [("hub", "term")]
    assert _hub(m)["blocked"] is False


def test_in_practice_a_held_database_is_only_written_down():
    m = Mini(on=frozenset())
    m.is_ = {"hub": HELD}
    assert m.run(5) == [] and m.say == []
    assert [n["did"] for n in m.notes] == ["would say so"]


def test_what_keeps_restarting_because_its_need_is_away_is_not_the_one_named():
    m = Mini()
    m.is_ = {"neo4j": SILENT, "brain-mcp": Answer(pid=100, tell="The Brain keeps restarting.")}
    m.run(3)
    assert m.say == [] and not any(n["service"] == "brain-mcp" for n in m.notes)
    m.is_ = {"brain-mcp": Answer(pid=100, tell="The Brain keeps restarting.")}
    m.run()
    assert m.say == ["The Brain keeps restarting."]


@pytest.mark.parametrize("name", ["hub-node", "team-supervisor"])
def test_one_that_does_not_stay_up_is_said_once_though_each_new_process_looks_well(name):
    m = Mini()
    m.run()
    for pid in range(
        200, 220
    ):  # dies every 40 seconds: every look finds another process, and it answers
        m.is_ = {name: Answer(ok=True, pid=pid)}
        m.run()
    assert m.steps == [] and len(m.say) == 1
    assert "keeps restarting" in m.say[0] and ROWS[name].called in m.say[0]
    m.is_ = {name: Answer(ok=True, pid=219)}
    m.run(35)
    assert len(m.say) == 1 and not m.state["services"][name]["blocked"]


@pytest.mark.parametrize("every", [6, 7])
def test_one_that_dies_every_few_minutes_is_said_once_not_again_and_again(every):
    m = Mini()
    for minute in range(240):
        m.is_ = {"team-supervisor": Answer(ok=True, pid=200 + minute // every)}
        m.run()
    assert len(m.say) == 1 and m.state["services"]["team-supervisor"]["blocked"]


def test_starts_in_a_deploy_or_by_the_keeper_or_while_the_hub_is_away_are_not_counted():
    m = Mini()
    m.run()
    for pid in range(200, 220, 2):
        m.is_ = {"hub-node": Answer(ok=True, pid=pid)}
        m.run(deploying=True)
        m.run()
    assert m.say == []
    m.is_ = {"team-supervisor": SILENT}
    m.run(3)
    m.is_ = {"team-supervisor": Answer(ok=True, pid=300)}
    m.run()
    assert m.state["services"]["team-supervisor"]["born"] == []
    for pid in range(400, 420):
        m.is_ = {"hub": SILENT, "hub-node": Answer(ok=True, pid=pid)}
        m.run()
    assert not any("wakes agents" in text for text in m.say)


def test_only_the_two_whose_starts_nothing_records_are_counted():
    assert {s.name for s in TABLE if s.counted} == {"hub-node", "team-supervisor"}
    m = Mini()
    for pid in range(200, 220):
        m.is_ = {"ollama": Answer(ok=True, pid=pid)}
        m.run()
    assert m.say == []
