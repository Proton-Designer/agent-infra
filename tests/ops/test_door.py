"""The public door from outside (ops/door.py, phase 8): each line of the design's table with stand-ins, and the looks themselves
against stand-in programs and a local address."""

from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from ops import door


class Seen:
    """A look whose answers a test sets; it writes down what was asked."""

    def __init__(self, status: int = 0, **found) -> None:
        self.pid = 4711
        self._status = status
        self.found = {
            "internet": True,
            "daemon": "ok",
            "local": True,
            "published": "ok",
            "connected": False,
            **found,
        }
        self.asked: list[str] = []

    def status(self) -> int:
        self.asked.append("status")
        return self._status

    def __getattr__(self, name: str):
        if name not in ("internet", "daemon", "local", "published", "connected"):
            raise AttributeError(name)

        def answer():
            self.asked.append(name)
            return self.found[name]

        return answer


class Days:
    """Looks five minutes apart, memory carried on, everything said and written collected."""

    def __init__(self, may_act: bool = True) -> None:
        self.now, self.memory, self.may_act = 1_000_000.0, {}, may_act
        self.said: list[str] = []
        self.steps: list[str] = []
        self.lines: list[tuple[str, str]] = []

    def look(
        self, seen: Seen, after: float = door.EVERY_S, quiet: str = "", busy: bool = False
    ) -> door.Verdict:
        self.now += after
        got = door.judge(self.memory, seen, self.now, self.may_act, quiet, busy=busy)
        self.memory = json.loads(json.dumps(got.memory))  # as it is kept on disk
        if got.say is not None:
            self.said.append(got.say)
        if got.step:
            self.steps.append(got.step)
        self.lines += [(n["what"], n["did"]) for n in got.notes]
        return got


def test_the_right_answer_is_a_refusal_and_asks_nothing_else():
    days, seen = Days(), Seen(401)
    for _ in range(5):
        days.look(seen)
    assert seen.asked == ["status"] * 5 and not days.said and not days.steps and not days.lines


def test_it_asks_once_in_five_minutes():
    days, seen = Days(), Seen(401)
    days.look(seen)
    days.look(seen, after=60)
    days.look(seen, after=60)
    assert seen.asked == ["status"]


def test_the_drill_may_look_more_often():
    seen = Seen(401)
    first = door.judge({}, seen, 1_000_000.0, True, every=30)
    door.judge(first.memory, seen, 1_000_040.0, True, every=30)
    assert seen.asked == ["status", "status"]


def test_an_answer_without_a_sign_in_is_told_at_once():
    days = Days()
    days.look(Seen(200))
    days.look(Seen(200))
    assert days.said == [door.OPEN_TEXT] and not days.steps


def test_two_wrong_answers_are_nothing_and_the_third_looks_for_the_place():
    days, seen = Days(), Seen(502)
    days.look(seen)
    days.look(seen)
    assert seen.asked == ["status", "status"]
    days.look(seen)
    assert seen.asked[2:] == ["status", "internet", "daemon", "local", "published", "connected"]


def three(days: Days, **found) -> Seen:
    seen = Seen(0, **found)
    for _ in range(3):
        days.look(seen)
    return seen


def test_no_internet_restarts_nothing_and_is_told_only_after_an_hour():
    days = Days()
    seen = three(days, internet=False)
    assert "daemon" not in seen.asked and not days.said and not days.steps
    for _ in range(12):
        days.look(seen)
    assert len(days.said) == 1 and "over an hour" in days.said[0] and "no internet" in days.said[0]
    assert not days.steps


def test_a_daemon_that_does_not_answer_is_stopped_and_ended_if_it_will_not():
    days = Days()
    three(days, daemon="silent")
    assert days.steps == ["term"]
    days.look(Seen(0, daemon="silent"), after=60)  # the same process is still there
    assert days.steps == ["term", "kill"]


def test_in_practice_it_only_says_would_restart():
    days = Days(may_act=False)
    seen = three(days, daemon="silent")
    for _ in range(3):
        days.look(seen)
    assert not days.steps and ("tailscaled does not answer", "would restart it") in days.lines


def test_the_public_app_not_answering_is_the_hubs_case():
    days = Days()
    seen = three(days, local=False)
    assert "published" not in seen.asked and not days.steps and not days.said


@pytest.mark.parametrize("published,text", [("gone", door.GONE_TEXT), ("wrong", door.WRONG_TEXT)])
def test_a_lost_or_wrong_setting_is_told_and_nothing_is_published(published, text):
    days = Days()
    three(days, published=published)
    days.look(Seen(0, published=published))
    assert days.said == [text] and not days.steps
    assert "apply" in door.GONE_TEXT


def test_a_signed_out_tailscale_is_told_and_not_restarted():
    days = Days()
    three(days, daemon="stopped")
    assert days.said == [door.SIGNED_OUT_TEXT] and not days.steps


def test_all_well_and_still_shut_restarts_once_and_then_tells():
    days = Days()
    seen = three(days)
    assert days.steps == ["term"] and not days.said
    seen.pid = 4712  # it came back as another process
    days.look(seen)
    days.look(seen)
    assert days.steps == ["term"] and days.said == [door.SHUT_TEXT]


@pytest.mark.parametrize("may_act", [True, False])
def test_nobody_is_cut_off_for_a_restart_in_practice_either(may_act):
    days = Days(may_act)
    three(days, connected=True)
    assert not days.steps
    assert days.lines == [
        (
            "the public door is shut although everything behind it answers",
            "would wait: somebody is connected through it",
        )
    ]


def test_no_second_restart_within_an_hour_also_after_the_door_was_open_again():
    days = Days()
    three(days, daemon="silent")
    back = Seen(401)
    back.pid = 4712  # launchd started it again
    days.look(back)
    seen = Seen(0, daemon="silent")
    seen.pid = 4712
    for _ in range(3):
        days.look(seen)
    assert days.steps == ["term"]
    for _ in range(9):
        days.look(seen)
    assert days.steps.count("term") == 2


def test_open_again_takes_the_sentence_back_and_starts_afresh():
    days = Days()
    three(days, published="gone")
    days.look(Seen(401))
    assert days.said == [door.GONE_TEXT, ""] and days.memory["bad"] == 0


def test_nothing_is_judged_during_a_deploy_and_the_count_starts_again():
    days, seen = Days(), Seen(0)
    days.look(seen)
    days.look(seen)
    days.look(seen, quiet="a deploy is at work")
    days.look(seen)
    days.look(seen)
    assert "internet" not in seen.asked and not days.steps


def test_a_run_in_which_the_keeper_did_something_else_writes_down_no_restart_and_the_next_one_does_it():
    days = Days()
    days.look(Seen(502, daemon="silent"))
    days.look(Seen(502, daemon="silent"))
    got = days.look(Seen(502, daemon="silent"), busy=True)
    assert (
        not got.step and got.memory["restarts"] == [] and not got.memory["tried"] and not days.lines
    )
    got = days.look(Seen(502, daemon="silent"), after=60)  # a minute later, not five
    assert got.step == "term" and days.lines == [("tailscaled does not answer", "term")]
    got = days.look(Seen(502, daemon="silent"), after=60, busy=True)  # the KILL is due
    assert not got.step and got.memory["term"]
    assert days.look(Seen(502, daemon="silent"), after=60).step == "kill"
    assert days.steps == ["term", "kill"]


def test_a_restart_that_practice_only_wrote_down_is_not_told_as_made_once_the_switch_is_on():
    days = Days(may_act=False)
    for _ in range(3):
        days.look(Seen(502))
    days.may_act = True
    days.look(Seen(502))
    assert days.said == [] and days.steps == []
    days.look(Seen(502), after=door.AGAIN_S)
    assert days.steps == ["term"] and door.SHUT_TEXT not in days.said


def test_no_more_than_four_restarts_a_day():
    days = Days()
    for _ in range(8):
        for _ in range(3):
            days.look(Seen(502, daemon="silent"), after=door.AGAIN_S)
    assert days.steps.count("term") == door.PER_DAY


def test_memory_that_does_not_fit_is_forgotten():
    got = door.judge(
        {"bad": "many", "restarts": [None, 5e12], "probed": 5e12}, Seen(401), 1000.0, True
    )
    assert (
        got.memory["bad"] == 0 and got.memory["restarts"] == [] and got.memory["probed"] == 1000.0
    )


# ------------------------------------------------------------------------------------------------------- the looks


def program(path: Path, body: str) -> str:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def address():
    class Answer(http.server.BaseHTTPRequestHandler):
        status, seen = 401, []

        def do_GET(self):  # noqa: N802
            Answer.seen.append(dict(self.headers))
            self.send_response(Answer.status)
            if Answer.status == 302:
                self.send_header("Location", "/somewhere")
            self.end_headers()

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield Answer, f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_the_look_at_the_address_takes_the_status_and_follows_nowhere(address):
    answer, base = address
    for status in (401, 200, 302, 502):
        answer.status = status
        assert door.Look(base).status() == status
    assert all("Authorization" not in h and "Cookie" not in h for h in answer.seen)
    assert door.Look("http://127.0.0.1:1").status() == 0
    assert door.Look("http://example.com").status() == 0  # plain http only to this machine


def test_the_daemon_is_asked_through_its_own_client(tmp_path, monkeypatch):
    cli = tmp_path / "ts"
    monkeypatch.setenv("TAILSCALE_BIN", str(cli))
    look = door.Look("https://x")
    assert look.daemon() == ""  # no client: cannot tell
    for body, want in (
        ('echo \'{"BackendState":"Running"}\'', "ok"),
        ('echo \'{"BackendState":"NeedsLogin"}\'', "stopped"),
        ("exit 1", "silent"),
        ("echo nonsense", ""),
    ):
        program(cli, body + "\n")
        assert look.daemon() == want, body
    monkeypatch.setattr(door, "LIMIT_S", 0.2)
    program(cli, "exec sleep 5\n")
    assert look.daemon() == "silent"


def test_somebody_on_22_or_5900_is_seen_and_doubt_counts_as_somebody(tmp_path, monkeypatch):
    lsof = tmp_path / "lsof"
    monkeypatch.setenv("DOOR_LSOF", str(lsof))
    look = door.Look("https://x", pid=4711)
    line = "tailscale 4711 a 9u IPv4 0x0 0t0 TCP 127.0.0.1:5{}->127.0.0.1:{} (ESTABLISHED)"
    for body, want in (
        (f"echo '{line.format(1000, 22)}'\n", True),
        (f"echo '{line.format(1001, 5900)}'\n", True),
        (f"echo '{line.format(1002, 8720)}'\n", False),
        ("exit 1\n", False),  # nothing found
        ("echo no such thing >&2; exit 1\n", True),
        ("exit 2\n", True),
    ):
        program(lsof, body)
        assert look.connected() is want, body
    assert door.Look("https://x", pid=0).connected() is False


def test_what_is_published_is_read_from_the_check(tmp_path, monkeypatch):
    check = tmp_path / "expose"
    monkeypatch.setenv("DOOR_EXPOSE", str(check))
    assert door.Look("https://x").published() == ""
    for code, said, want in (
        (0, "", "ok"),
        (3, "", "gone"),
        (1, "FAIL: 8443 is funnelled", "wrong"),
        (1, "tailscale status failed", ""),  # it could not look: not a finding
        (2, "", ""),
    ):
        body = f'[ "$1 $2" = "check --require" ] || exit 9\necho "{said}" >&2\nexit {code}\n'
        program(check, body)
        assert door.Look("https://x").published() == want, (code, said)


def test_a_name_lookup_that_hangs_is_no_answer_within_the_limit_and_is_counted(monkeypatch):
    release = threading.Event()

    def hangs(*a, **k):
        release.wait(60)
        raise socket.gaierror("no name")

    monkeypatch.setattr(socket, "getaddrinfo", hangs)
    monkeypatch.setattr(door, "LIMIT_S", 0.2)
    memory, written = {}, []
    try:
        for i in range(3):
            began = time.monotonic()
            got = door.judge(
                memory,
                door.Look("https://hub.example.invalid"),
                1_000_000.0 + i * door.EVERY_S,
                True,
                begin=written.append,
            )
            assert time.monotonic() - began < 5, "the look waited for the lookup"
            memory = got.memory
    finally:
        release.set()
    assert (
        memory["bad"] == 3
        and not memory["looking"]
        and [m["looking"] for m in written] == [True] * 3
    )
    assert [n["what"] for n in got.notes] == ["the public door is shut and there is no internet"]


def test_a_run_ended_in_the_middle_of_a_look_counts_as_no_answer():
    written: list = []
    seen = Seen(401)

    class Killed(Exception):
        pass

    def dies() -> int:
        raise Killed

    seen.status = dies  # type: ignore[method-assign]
    with pytest.raises(Killed):
        door.judge({}, seen, 1_000_000.0, True, begin=written.append)
    got = door.judge(written[0], Seen(502), 1_000_060.0, True)  # a minute later: not due yet
    assert (
        got.memory["bad"] == 1 and got.memory["since"] == 1_000_000.0 and not got.memory["looking"]
    )


def test_the_run_has_one_limit_for_all_the_looks_and_past_it_nothing_is_done(monkeypatch):
    monkeypatch.setattr(door, "LOOK_S", 0.5)
    asked: list = []

    class Slow(door.Look):
        def status(self) -> int:
            return self._ask(lambda: 502, 5.0, 0)

        def internet(self) -> bool:
            return self._ask(lambda: True, 5.0, False)

        def daemon(self) -> str:
            asked.append("daemon")
            return self._ask(lambda: time.sleep(3) or "ok", 5.0, "silent")

        def connected(self) -> bool:
            asked.append("connected")
            return False

    memory = {**door.fresh(), "bad": door.BAD}
    got = door.judge(memory, Slow("https://x", pid=4711), 1_000_000.0, True)
    assert asked == ["daemon"] and not got.step and got.say is None and not got.notes
    assert got.memory["restarts"] == [] and got.memory["bad"] == door.BAD + 1


@pytest.mark.guard
def test_it_stays_readable_by_apples_python():
    got = (
        subprocess.run(  # noqa: S603
            ["/usr/bin/python3", "-c", "import sys; sys.path.insert(0, 'ops'); import door"],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            env={"PATH": os.environ["PATH"]},
        )
        if Path("/usr/bin/python3").exists()
        else None
    )
    assert got is None or got.returncode == 0
