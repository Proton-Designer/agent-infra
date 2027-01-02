"""PLAN-NUMBERS 3: Claude's own "limit reached" answer stops a team whether or not a figure said so; the host says it."""

import json
import time
from datetime import UTC, datetime

import pytest

from hub_teams import identity, supervisor
from tests.hub_teams.test_adopted import E1, LEAD
from tests.hub_teams.test_identity import SID, IdRig

SAID = "You've hit your usage limit · resets 7pm"


def line(at: float, error: str | None = "rate_limit", text: str = SAID, **extra) -> str:
    e = {
        "type": "assistant",
        "timestamp": datetime.fromtimestamp(at, UTC).isoformat().replace("+00:00", "Z"),
        "message": {"content": [{"type": "text", "text": text}]},
        **({"error": error} if error else {}),
        **extra,
    }
    return json.dumps(e) + "\n"


def test_only_a_limit_answer_that_is_the_last_reply_counts(tmp_path):
    now, tr = time.time(), tmp_path / "t.jsonl"
    note = json.dumps({"type": "user"}) + "\nnot json\n"
    tr.write_text(
        line(now, None, "done") + line(now) + note + line(now, None, "x", isSidechain=True)
    )
    assert identity.limit_stop(tr, now - 60) == SAID
    tr.write_text(line(now) + line(now + 1, None, "done"))  # answered since: over
    assert identity.limit_stop(tr, now - 60) == ""
    tr.write_text(line(now, "authentication_failed", "Login expired"))
    assert identity.limit_stop(tr, now - 60) == ""
    tr.write_text(line(now - 3600))  # from before this session was started
    assert identity.limit_stop(tr, now - 60) == ""
    assert identity.limit_stop(None, now) == "" == identity.limit_stop(tmp_path / "gone", now)
    tr.write_text(line(now))
    assert identity.limit_stop(tr, 0) == ""  # no record of the start: nobody can tell


@pytest.fixture
def idrig(tmp_path):
    return IdRig(tmp_path)


def test_a_member_stopped_at_the_limit_is_said_once(idrig, tmp_path, monkeypatch):
    tr = tmp_path / "t.jsonl"
    tr.write_text(line(time.time()))
    monkeypatch.setattr(
        supervisor.TeamSupervisor,
        "_session_since",
        lambda self, spec, m: (tr if m.agent_id == E1 else None, 1.0),
    )
    for a in SID:
        idrig.host.claude(a)
    idrig.tick(400)
    idrig.tick(200)
    said = [(to, text) for to, text, d in idrig.hub.dms if d.get("dialog") == "limit_screen"]
    assert [to for to, _ in said] == [LEAD]
    assert "usage limit" in said[0][1] and SAID in said[0][1] and E1 in said[0][1]
    assert idrig.host.typed == [] and idrig.host.killed == []
