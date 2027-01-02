"""F12: a Claude login ends while a team works. Signing in is a person's job at another company, so the drill plays that person, with
a made-up code on the hub's own page. All the rest must come by itself: it is said, what is written meanwhile waits unread instead
of being spent on turns that fail, and after the sign-in both members go on in the same conversation and answer all of it.

The window that only SHOWS the line (the older form of this row) is part of it: the members print it, as Claude Code does."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from scripts.breakit import copy, guard, member, rows_node, team
from scripts.breakit.rows import GREEN, RED, Result, row

TOLD_S = 420  # the supervisor looks at every login each 5 minutes
BACK_S = 180  # from the code to the last answer
OWNER = "owner@example.com"


def _login(c: copy.Copy, folder: str, ends: datetime, **more: Any) -> None:
    at = guard.inside(c.root / "home" / folder, c.root)
    at.mkdir(parents=True, exist_ok=True)
    kept = {"loggedIn": True, "authMethod": "claude.ai", "email": OWNER, "orgId": "org-1", "loginExpiresAt": ends.isoformat(), **more}  # fmt: skip
    (at / member.LOGIN).write_text(json.dumps(kept))
    who = {"oauthAccount": {"emailAddress": OWNER, "organizationUuid": "org-1"}}
    (at / ".claude.json").write_text(json.dumps(who))


def _claude(c: copy.Copy) -> Path:
    """A `claude` of the copy that runs member.py, under the name the supervisor looks for."""
    exe = c.root / "bin" / "working" / "claude"
    exe.parent.mkdir(exist_ok=True)
    exe.write_text(f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(Path(member.__file__))!r}, run_name='__main__')\n")  # fmt: skip
    exe.chmod(0o755)
    return exe


def _supervisor(c: copy.Copy, **more: str) -> None:
    if "provisioner" not in c.tokens:
        c.make_token("provisioner", "agent", "create", "team-provisioner", "--kind", "claude_code", "--tier", "local", "--machine", team.HOST, "--scopes", team.SCOPES)  # fmt: skip
    if c.loaded("team-supervisor"):
        c.stop_job("team-supervisor")
    accounts = guard.inside(c.root / "state" / "accounts", c.root)
    env = team.supervisor_env(c, CLAUDE_ACCOUNTS_FILE=str(accounts), DRILL_SIGNINS="1", **more)
    env["TEAM_CLAUDE"] = str(_claude(c))
    c.start_job("team-supervisor", [sys.executable, "-m", "scripts.breakit.supervise"], env)


def did(c: copy.Copy, agent: str, what: str, after: float = 0) -> list[dict[str, Any]]:
    """What this member wrote down of itself."""
    try:
        lines = (c.root / "home" / member.LOGS / f"{agent}.jsonl").read_text().splitlines()
    except OSError:
        return []
    return [x for x in map(json.loads, lines) if x["what"] == what and x["at"] >= after]


def _ask(c: copy.Copy, to: str, text: str) -> int:
    return int(team._post(c, f"/v1/dm/{to}/messages", {"body": text})["seq"])  # noqa: SLF001


def _page(c: copy.Copy, path: str, form: dict[str, str] | None = None) -> str:
    """A page of the console as the owner's own session sees it, or one press on it."""
    url = guard.url(f"http://127.0.0.1:{copy.HUB_PORT}{path}")
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    req = urllib.request.Request(url, data=data, headers={"Cookie": f"hub_session={c.tokens['owner']}", "HX-Request": "true"})  # fmt: skip  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=20) as got:  # noqa: S310
            return got.read().decode()
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}"


def _said(c: copy.Copy, account: str, after: float) -> list[str]:
    """What the owner was told of this account since `after`."""
    at = datetime.fromtimestamp(after, UTC).isoformat()[:19]
    con = sqlite3.connect(f"file:{c.db}?mode=ro", uri=True, timeout=10)
    try:
        got = con.execute(
            "SELECT body FROM messages WHERE created_at >= ? AND json_extract(data,'$.kind')='claude_signin'"
            " AND json_extract(data,'$.account')=? ORDER BY seq",
            (at, account),
        ).fetchall()
    finally:
        con.close()
    return [str(body) for (body,) in got]


def _board_on(c: copy.Copy) -> None:
    """Home with its own "Needs you", as the live hub has it."""
    con = sqlite3.connect(c.db, timeout=30)
    with con:
        con.execute(
            "INSERT OR REPLACE INTO hub_state(key, value, updated_at) VALUES ('board_mode','on',?)",
            (datetime.now(UTC).isoformat(),),
        )
    con.close()


def _on_home(c: copy.Copy, account: str) -> bool:
    """Home has the account's item, and it leads to the sign-in."""
    html = _page(c, "/dashboard/home-next/body")
    return account in html and "Sign in again" in html


def _state(html: str) -> str:
    got = re.search(r'data-state="(\w+)"', html)
    return got.group(1) if got else html[:80]


def _sign_in(c: copy.Copy, account: str) -> str:
    """The person's part, on the hub's page: press, wait for the link, hand in the code. "" when it ended well, else why not."""
    at = f"/dashboard/accounts/{team.HOST}/{account}"
    _page(c, f"{at}/signin", {})
    if copy.wait_for(lambda: _state(_page(c, f"{at}/signin")) in ("link", "failed"), 60, 1) is None:
        return f"no link within 60 s: {_state(_page(c, f'{at}/signin'))}"
    attempt = re.search(r'name="a" value="([^"]+)"', _page(c, f"{at}/signin"))
    if attempt is None:
        return "the sign-in failed before the link"
    _page(c, f"{at}/code", {"a": attempt.group(1), "code": "right#made-up"})
    copy.wait_for(lambda: _state(_page(c, f"{at}/signin")) in ("done", "failed"), BACK_S, 1)
    state = _state(_page(c, f"{at}/signin"))
    return "" if state == "done" else f"the page stands at '{state}'"


def _ended(c: copy.Copy, r: Result, tag: str = "", **planted: str) -> None:
    """`tag`: a team and an account of its own for each row, for two rows of one run share the copy. An account that was told of
    as signed out is not told of again for 6 hours."""
    account, team_id = f"claude-drill{tag}", f"drillsignin{tag}"  # its folder: HOME/.<account>
    members = (f"{team_id}-lead-1", f"{team_id}-engineer-1")
    now = datetime.now(UTC)
    _login(c, ".claude", now + timedelta(days=25))
    _login(c, f".{account}", now + timedelta(days=25), id="first")
    folder = c.root / "home" / f".{account}"
    (folder / member.ENDED).unlink(missing_ok=True)
    _board_on(c)
    rows_node.ensure(c)
    _supervisor(c, **planted)
    try:
        team.create(c, team_id, f"Drill sign-in team{tag}", policies={"claude_account": account})
        ends = {("_run", "succeeded"), ("_run", "failed")}
        copy.wait_for(lambda: bool(ends & set(team.run_states(c, team_id))), 360, 2)
        if ("_run", "succeeded") not in team.run_states(c, team_id):
            raise RuntimeError(f"the team did not start: {team.run_states(c, team_id)[-3:]}")
        if pid := team.server_pid(c):
            c.ledger.process(pid, "tmux server")
        c.note_family("team-supervisor")
        before = {a: _ask(c, a, "Before: are you there?") for a in members}
        if copy.wait_for(lambda: all(_answered(c, a) >= {before[a]} for a in members), 120) is None:
            raise RuntimeError("the members did not answer while the login was good")
        talk = {a: did(c, a, "answered")[-1]["session"] for a in members}

        t0 = time.time()
        _login(c, f".{account}", datetime.now(UTC) - timedelta(seconds=1), id="first")
        (folder / member.ENDED).write_text("first\n")
        asked = {a: [_ask(c, a, "One, while signed out")] for a in members}
        noticed = copy.wait_for(lambda: all(did(c, a, "failed", t0) for a in members), 120)
        for a in members:
            asked[a].append(_ask(c, a, "Two, while signed out"))
        told = copy.wait_for(lambda: bool(_said(c, account, t0)), TOLD_S, 2)
        on_home = copy.wait_for(lambda: _on_home(c, account), 30, 2) is not None
        for a in members:
            asked[a].append(_ask(c, a, "Three, while signed out"))
        time.sleep(20)  # long enough for a ring that should not come
        wasted = {a: len(did(c, a, "failed", t0)) for a in members}

        t1 = time.time()
        why = _sign_in(c, account)
        all_in = copy.wait_for(
            lambda: all(_answered(c, a) >= set(asked[a]) for a in members),
            max(1.0, BACK_S - (time.time() - t1)),
        )
        back = time.time() - t1
        answers = [x["seq"] for a in members for x in did(c, a, "answered", t0)]
        missing = sorted({s for a in members for s in asked[a]} - set(answers))
        same = all({x["session"] for x in did(c, a, "answered", t1)} == {talk[a]} for a in members)
        r.detected = (
            ("both turns failed, " if noticed is not None else "NOT seen by the members, ")
            + (
                f"the owner told after {told:.0f} s, {'with' if on_home else 'WITHOUT'} the button on Home"
                if told is not None
                else f"the owner NOT told within {TOLD_S} s"
            )  # fmt: skip
        )
        r.recovered = (
            f"{back:.0f} s after a person signed in: all {len(answers)} messages of the time without a login answered, "
            + ("same conversations" if same else "in OTHER conversations")
            if all_in is not None
            else f"not within {BACK_S} s of the sign-in: {len(missing)} messages unanswered"
        ) + (f"; {why}" if why else "")
        r.says = "; ".join(_said(c, account, t0)) or "nothing"
        r.note = f"green = told, at most 2 failed turns each ({', '.join(str(n) for n in wasted.values())}), and after the sign-in everything answered once by itself; the login itself is made up"
        ok = (
            told is not None
            and on_home
            and len(_said(c, account, t0)) == 1
            and max(wasted.values()) <= 2
            and not why
            and all_in is not None
            and same
            and len(answers) == len(set(answers))
        )
        r.colour = GREEN if ok else RED
    finally:
        c.stop_job("team-supervisor")
        team.tmux(c, "kill-session", "-t", f"team-{team_id}")


def _answered(c: copy.Copy, agent: str) -> set[int]:
    return {x["seq"] for x in did(c, agent, "answered")}


@row("sign-in-expired", "Claude sign-ins", "the Claude login of a team ends while both members work and are written to")  # fmt: skip
def sign_in_expired(c: copy.Copy, r: Result) -> None:
    _ended(c, r)


@row("planted-nobody-brought-back", "planted check", "the same, but nobody is started again after the sign-in: must turn red")  # fmt: skip
def planted_not_back(c: copy.Copy, r: Result) -> None:
    _ended(c, r, "-two", DRILL_NO_RETURN="1")
