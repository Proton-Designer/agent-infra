"""After a restart of the Mac Mini: what came back by itself, when, and what did not. The keeper writes it, a minute at a time; nobody
restarts the Mac for it. It repairs nothing: that is the keeper's judgement, which begins ten minutes after the start.

run/boot.json is the list being made: {boot, started, first: seconds from the start of the Mac to the first look, well: {service:
seconds from the start of the Mac}, done, missing}. It is done when everything that
is installed and not switched off on purpose has been well once and every other job of ours is loaded, or WATCH_S after the
first look. Then it is one
line in run/boots.jsonl, and what is missing is one sentence for Ayman, taken back when it does come after all. Standard library only,
and no syntax newer than Python 3.9."""

from __future__ import annotations

import glob
import json
import os
import time

WATCH_S = (
    15 * 60
)  # the keeper begins to repair after 10; what is not there after 15 did not come by itself
GAP_S = (
    3 * 60
)  # no look for so long: the Mac slept, or the keeper was away. That time does not count
LATE_LOOK_S = 24 * 3600  # so long the sentence is taken back when the rest comes
OURS = "com.agent-infra."


def look(before: dict, boot: str, age: float, now: float, wanted: dict, well: list, unloaded: list) -> dict:  # fmt: skip
    """The list after one more look. wanted = {service: its name in a sentence}, well = the services that answer now, unloaded =
    our other jobs that launchd does not have."""
    if not boot or age <= 0:
        return before  # this Mac does not say which start it is: no list
    if before.get("boot") != boot:
        # the very first look ever: nothing can be said about who came when. Otherwise the time runs from the first look, not from the
        # start of the Mac: none of our programs runs before somebody has signed in, and that may be hours later
        unseen = not before
        before = {"boot": boot, "started": now - age, "first": age, "last": age, "well": {}, "done": unseen, "missing": [], "unseen": unseen}  # fmt: skip
        if unseen:
            return before
    out = {**before, "well": dict(before["well"])}
    if out.get("unseen") or (out["done"] and not out["missing"]):
        return out
    if not out["done"]:
        gap = age - out["last"]
        if gap > GAP_S:
            out["first"] += gap
        out["last"] = age
    watched = age - out["first"]
    if watched > LATE_LOOK_S:
        return out
    for name in well:
        if name in wanted:
            out["well"].setdefault(name, round(age))
    missing = [name for name in wanted if name not in out["well"]] + list(unloaded)
    if out["done"]:
        out["missing"] = [m for m in out["missing"] if m in missing]
    elif not missing or watched >= WATCH_S:
        out["done"], out["missing"] = True, missing
    return out


def sentence(state: dict, wanted: dict) -> str:
    missing = state.get("missing") or []
    if not state.get("done") or not missing:
        return ""
    at = time.strftime("%H:%M", time.localtime(state["started"]))
    names = [wanted.get(m, f"the job {m}") for m in missing]
    return f"The Mac Mini was restarted at {at}. Not back by itself after {WATCH_S // 60} minutes: {', '.join(names)}."


def jobs(agents: str, known: set, loaded, off) -> list:
    """Our installed jobs that the table does not name and launchd does not have; one switched off on purpose is none of them.
    `loaded(label)` is False only when launchd says so."""
    out = []
    for path in sorted(glob.glob(os.path.join(glob.escape(agents), OURS + "*.plist"))):
        label = os.path.basename(path)[: -len(".plist")]
        if label not in known and loaded(label) is False and not off(label):
            out.append(label[len(OURS) :])
    return out


def keep(run: str, state: dict) -> None:
    with open(os.path.join(run, "boots.jsonl"), "a") as f:
        f.write(json.dumps(state) + "\n")


def said(state: dict) -> str:
    """For the report."""
    if not state:
        return ""
    at = time.strftime("%d %b %H:%M", time.localtime(state["started"]))
    if state.get("unseen"):
        return f"last restart of the Mac: {at}; nobody noted what came back"
    came = ", ".join(f"{n} {s} s" for n, s in sorted(state["well"].items(), key=lambda x: x[1]))
    missing = ", ".join(state["missing"]) or ("nothing" if state["done"] else "still looking")
    return f"last restart of the Mac: {at}; came back: {came or 'nothing yet'}; missing: {missing}"
