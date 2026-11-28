"""`hub role grant|remove|list` (ROLE-CLI): the local admin way to give roles; audited as system-cli, exit 2 on refusal."""

import json
import sqlite3

from typer.testing import CliRunner

from hub.cli import app
from hub.messages import roles

runner = CliRunner()


def run(db, *args):
    return runner.invoke(app, [*args, "--db", db])


def setup(tmp_path, *agents):
    db = str(tmp_path / "d" / "hub.db")
    assert run(db, "init").exit_code == 0
    for a in agents:
        r = run(db, "agent", "create", a, "--kind", "sdk_worker", "--scopes", "hub:read")
        assert r.exit_code == 0, r.output
    return db


def rows(db, sql):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql).fetchall()
    finally:
        c.close()


def held(db):
    return rows(db, "SELECT role, agent_id, added_by FROM role_holders ORDER BY role, agent_id")


def audits(db):
    got = rows(
        db,
        "SELECT agent_id, action, target, detail FROM audit_log WHERE action LIKE 'role.%' ORDER BY rowid",
    )
    return [(a, b, c, json.loads(d)) for a, b, c, d in got]


def test_grant_list_remove_audited_with_the_setting_off(tmp_path, monkeypatch):
    monkeypatch.setattr(roles, "ON", False)
    db = setup(tmp_path, "w", "x")
    assert "no role has a holder" in run(db, "role", "list").output
    r = run(db, "role", "grant", "reviewer", "w")
    assert r.exit_code == 0 and "w holds reviewer@" in r.output, r.output
    assert run(db, "role", "grant", "Reviewer@", "x").exit_code == 0  # as the console takes it
    assert held(db) == [("reviewer", "w", "system-cli"), ("reviewer", "x", "system-cli")]
    listed = run(db, "role", "list").output
    assert "reviewer@" in listed and "w (" in listed and "x (" in listed
    r = run(db, "role", "remove", "reviewer", "w")
    assert r.exit_code == 0 and "removed" in r.output
    assert held(db) == [("reviewer", "x", "system-cli")]
    again = run(db, "role", "remove", "reviewer", "w")
    assert again.exit_code == 0 and "nothing to change" in again.output
    assert audits(db) == [
        ("system-cli", "role.grant", "w", {"role": "reviewer", "ok": True}),
        ("system-cli", "role.grant", "x", {"role": "reviewer", "ok": True}),
        ("system-cli", "role.remove", "w", {"role": "reviewer", "ok": True}),
    ]


def test_refusals_exit_2_and_write_nothing(tmp_path):
    db = setup(tmp_path, "w", "gone")
    assert run(db, "agent", "revoke", "gone").exit_code == 0
    for role, agent, why in (
        ("x", "w", "role: 2-32"),
        ("bad_name", "w", "role: 2-32"),
        ("reviewer", "ayman", "a role is for an agent"),
        ("reviewer", "system", "a role is for an agent"),
        ("reviewer", "ghost", "agent not found"),
        ("reviewer", "gone", "agent not found"),
    ):
        r = run(db, "role", "grant", role, agent)
        assert r.exit_code == 2 and why in r.output, (role, agent, r.output)
    assert held(db) == [] and audits(db) == []
    assert rows(db, "SELECT 1 FROM roles") == []


def test_a_revoked_holder_can_still_be_removed(tmp_path):
    db = setup(tmp_path, "w")
    assert run(db, "role", "grant", "reviewer", "w").exit_code == 0
    assert run(db, "agent", "revoke", "w").exit_code == 0
    r = run(db, "role", "remove", "reviewer", "w")
    assert r.exit_code == 0 and "removed" in r.output, r.output
    assert held(db) == []
