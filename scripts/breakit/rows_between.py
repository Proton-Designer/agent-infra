"""Small changes between two big releases (foundry/ship/between.py) on the copy: the real ship tool, the real `prod.sh deploy` and the
copy's own hub with real cards, from the drill's throwaway clone. Its full check is a word in a file, so that red comes when asked."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from hubkit import Hub
from scripts.breakit import copy, guard, team
from scripts.breakit.rows import GREEN, RED, Result, row
from scripts.breakit.rows_deploy import PORTS, Deploys, deploys

WAIT_S = 180  # longer than one deploy of the copy, so the second small one comes before the first one's own check
WORD = "the drill says red"
MAKEFILE = """check:
\t@echo x >> {count}
\t@! grep -rqs '{word}' hub/console
\t@{python} hub_teams/jobs.py pass record
handin:
\t@true
"""
TAKES_BACK = 'if live not in got["heads"]:'


class Line:
    """The clone's main as a repository that ships: a release that is live, and cards of the drill's team."""

    def __init__(self, c: copy.Copy, r: Result, planted: bool) -> None:
        team.ensure(c)
        self.c, self.d = c, deploys(c)
        self.key, self.count = r.key, c.root / "state" / f"checks-{r.key}"
        self.tip = self.d.git("rev-parse", "HEAD")
        self.tool = c.root / f"ship-{r.key}"
        shutil.copytree(copy.REPO / "foundry" / "ship", self.tool, ignore=shutil.ignore_patterns("__pycache__"))  # fmt: skip
        if planted:
            run = self.tool / "run.py"
            text = run.read_text()
            if text.count(TAKES_BACK) != 1:
                raise RuntimeError(f"nothing to switch off: {TAKES_BACK!r} is not in run.py")
            run.write_text(text.replace(TAKES_BACK, "if True:"))
        self.d.git("checkout", "-q", "-B", "main", self.d.a)
        (self.d.src / "Makefile").write_text(MAKEFILE.format(count=self.count, word=WORD, python=sys.executable))  # fmt: skip
        self.before = self.d.commit("the drill's own full check")
        for left in (self.d.src / ".git").glob("ship-*"):
            left.unlink()  # what the row before this one left unchecked, or red
        self.ships: list[subprocess.Popen[bytes]] = []
        self._reviews(True)
        self.d.start_at(self.before)
        if copy.wait_for(c.ready, 240, 2) is None:
            raise RuntimeError("the copy's hub is not ready after the first deploy")
        tokens = c.data / "member-tokens"
        names = sorted(p.name for p in tokens.glob(f"{team.TEAM}-*"))
        self.lead = next(n for n in names if "-lead-" in n)
        self.engineer = next(n for n in names if "-engineer-" in n)
        self.token = {n: (tokens / n).read_text().strip() for n in (self.lead, self.engineer)}
        self.out: dict[str, Path] = {}

    def _reviews(self, on: bool) -> None:
        """The deployed hub knows reviews on cards, as the live one does; the other deploy rows run without."""
        path = self.c.root / "state" / "deploy.json"
        given = json.loads(path.read_text())
        given["env"].pop("HUB_PIPELINE_TRUTH", None)
        if on:
            given["env"]["HUB_PIPELINE_TRUTH"] = "1"
        path.write_text(json.dumps(given))

    def hub(self, who: str) -> Hub:
        return Hub(guard.url(f"http://127.0.0.1:{copy.HUB_PORT}"), self.token[who])

    def change(self, name: str, text: str) -> str:
        d: Deploys = self.d
        d.git("checkout", "-q", "-b", f"{self.key}-{name}", "main")
        (d.src / "hub" / "console" / f"drill_{name}.py").write_text(text)
        (d.src / "tests" / f"test_drill_{name}.py").write_text("def test_x():\n    pass\n")
        d.git("add", "hub/console", "tests")
        sha = d.commit(f"{self.key} {name}")
        d.git("checkout", "-q", "main")
        return sha

    def card(self, name: str, sha: str) -> str:
        """Made by the lead, handed in by the engineer, approved for exactly this commit."""
        lead, engineer = self.hub(self.lead), self.hub(self.engineer)
        card = lead.add_task(team.TEAM, f"{self.key} {name}", "the drill", self.engineer)["id"]
        engineer.move(card, "in_progress")
        engineer.move(card, "review", note=f"{sha}", reviewer=self.lead)
        lead.request("POST", f"/v1/tasks/{card}/verdict", {"verdict": "APPROVE", "sha": sha, "note": "the drill"})  # fmt: skip
        return card

    def ship(self, name: str, sha: str, card: str, small: bool) -> subprocess.Popen[bytes]:
        for job in PORTS:
            self.c.ledger.job(guard.label(guard.LABEL_PREFIX + job))
        given: dict[str, Any] = {"repo": str(self.d.src), "card": card, "sha": sha, "execute": True}
        if small:
            given |= {"check": "after", "tests": [f"tests/test_drill_{name}.py"]}
        env = self.d.env(DEPLOY_SOAK_S="0") | {
            "PYTHONPATH": str(copy.REPO), "HUB_URL": f"http://127.0.0.1:{copy.HUB_PORT}", "HUB_TOKEN": self.token[self.lead],
            "AGENT_TEAM_AGENT": self.lead, "AGENT_JOBS_DIR": str(self.c.root / "state" / "jobs-between"),
            "SHIP_BETWEEN": "1", "SHIP_BETWEEN_WAIT_S": str(WAIT_S),
        }  # fmt: skip
        self.out[name] = self.c.root / "state" / f"{self.key}-{name}.json"
        with self.out[name].open("wb") as out:
            p = subprocess.Popen([sys.executable, str(self.tool / "run.py")], stdin=subprocess.PIPE, stdout=out, env=env, start_new_session=True)  # fmt: skip
        self.c.ledger.process(p.pid, f"ship {name}")
        self.ships.append(p)
        assert p.stdin
        p.stdin.write(json.dumps(given).encode())
        p.stdin.close()
        return p

    def said(self, name: str) -> dict[str, Any]:
        text = self.out[name].read_text()
        return json.loads(text) if text.strip() else {"ok": None, "line": "it did not end", "steps": []}  # fmt: skip

    def small(self, name: str, text: str) -> tuple[subprocess.Popen[bytes], str, float | None]:
        """(its ship, its card, seconds until it was live and the hub answered)"""
        sha = self.change(name, text)
        card = self.card(name, sha)
        t0 = time.time()
        p = self.ship(name, sha, card, small=True)

        git = self.d.src / ".git"

        def live() -> bool:
            """Its deploy has ended, not only begun: the deploy folder changes first, the services minutes later."""
            try:
                if card not in (git / "ship-between.json").read_text():
                    return False
                with (git / "ship-between.lock").open(
                    "w"
                ) as lock:  # held from before the deploy until it is over
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return False
            return self.c.ready()

        copy.wait_for(lambda: live() or p.poll() is not None, 420, 1)
        took = time.time() - t0 if live() else None
        time.sleep(5)  # the turn is given back just after
        return p, card, took

    def stage(self, card: str) -> str:
        con = sqlite3.connect(f"file:{self.c.db}?mode=ro", uri=True, timeout=10)
        try:
            return str(con.execute("SELECT state FROM tasks WHERE message_id=?", (card,)).fetchone()[0])  # fmt: skip
        finally:
            con.close()

    def checks(self) -> int:
        return len(self.count.read_text().split()) if self.count.exists() else 0

    def end(self) -> None:
        self.d.git("checkout", "-q", "-f", "-B", "main", self.tip)  # the drill's own clone
        for p in self.ships:  # each leads a group of its own, and this row started it
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGTERM)
                p.wait(60)
        self._reviews(False)
        self.d.end()


def _secs(took: float | None) -> str:
    return f"{took:.0f} s" if took is not None else "never"


@row("ship-between", "deploy", "two small changes wait while big releases go out: they go live between them, one full check for all")  # fmt: skip
def between_row(c: copy.Copy, r: Result) -> None:
    w = Line(c, r, planted=False)
    try:
        one, _, t1 = w.small("one", "X = 1\n")
        two, _, t2 = w.small("two", "X = 2\n")
        unchecked = w.checks()
        sha = w.change("big", "X = 3\n")
        big = w.ship("big", sha, w.card("big", sha), small=False)
        for p in (big, two, one):
            p.wait(900)
        said = {n: w.said(n) for n in ("one", "two", "big")}
        head = w.d.git("rev-parse", "main")
        r.detected = f"small ones live after {_secs(t1)} and {_secs(t2)}, {unchecked} full checks until then"  # fmt: skip
        r.recovered = f"the release after them: {w.checks()} full check for all three; live: {'all of main' if w.d.deployed() == head else 'NOT main'}"  # fmt: skip
        r.says = " | ".join(f"{n}: {x['line']}; {x['steps'][-1:]}" for n, x in said.items())[:600]
        good = all(x["ok"] for x in said.values()) and t1 is not None and t2 is not None
        r.colour = GREEN if good and unchecked == 0 and w.checks() == 1 and w.d.deployed() == head and not w.d.up() else RED  # fmt: skip
    finally:
        w.end()


def _red(c: copy.Copy, r: Result, planted: bool) -> None:
    w = Line(c, r, planted)
    try:
        one, card1, t1 = w.small("one", f"X = '{WORD}'\n")
        two, card2, t2 = w.small("two", "X = 2\n")
        two.wait(WAIT_S + 600)
        one.wait(300)
        said = w.said("two")
        back = w.d.deployed() == w.before
        up = copy.wait_for(c.ready, 120, 2) is not None and not w.d.up()
        stages = [w.stage(x) for x in (card1, card2)]
        r.detected = f"live after {_secs(t1)} and {_secs(t2)}; their own full check: {'red' if 'FULL CHECK RED' in said['line'] else 'not red'}"  # fmt: skip
        r.recovered = ("what was live before both is live again" if back else "the red one is STILL live") + f"; hub answers: {up}; cards: {stages}"  # fmt: skip
        r.says = said["line"][:600]
        r.colour = GREEN if back and up and stages == ["working", "working"] and t1 is not None and t2 is not None else RED  # fmt: skip
    finally:
        w.end()


@row("ship-between-red", "deploy", "two small changes are live, and the full check of the first is red: both are taken back, both cards too")  # fmt: skip
def between_red(c: copy.Copy, r: Result) -> None:
    _red(c, r, planted=False)


@row("planted-ship-between", "planted check", "the same with the taking back switched off in the ship tool: must turn red")  # fmt: skip
def planted_between(c: copy.Copy, r: Result) -> None:
    _red(c, r, planted=True)
