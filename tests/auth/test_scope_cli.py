"""`hub agent grant` / `revoke-scope` (TASK-053): tier ceiling, idempotent, audited, exit 2 on refusal."""

import json
import sqlite3

from typer.testing import CliRunner

from hub.auth import scopes as sc
from hub.cli import app
from hub.console import register

runner = CliRunner()


def setup(tmp_path, tier="local", scopes="hub:read,hub:send"):
    db = str(tmp_path / "d" / "hub.db")
    assert runner.invoke(app, ["init", "--db", db]).exit_code == 0
    r = runner.invoke(
        app,
        [
            "agent",
            "create",
            "w",
            "--kind",
            "sdk_worker",
            "--tier",
            tier,
            "--scopes",
            scopes,
            "--db",
            db,
        ],
    )
    assert r.exit_code == 0, r.output
    return db


def held(db, agent="w"):
    c = sqlite3.connect(db)
    try:
        return set(
            json.loads(c.execute("SELECT scopes FROM agents WHERE id=?", (agent,)).fetchone()[0])
        )
    finally:
        c.close()


def audits(db):
    c = sqlite3.connect(db)
    try:
        return c.execute(
            "SELECT agent_id, action, target, detail FROM audit_log WHERE action LIKE 'agent.%grant'"
            " OR action='agent.revoke_scope'"
        ).fetchall()
    finally:
        c.close()


def test_grant_adds_scope_audited_and_is_idempotent(tmp_path):
    db = setup(tmp_path)
    r = runner.invoke(app, ["agent", "grant", "w", "hub:goals,hub:tasks", "--db", db])
    assert r.exit_code == 0, r.output
    assert {"hub:goals", "hub:tasks", "hub:read"} <= held(db)
    rows = audits(db)
    assert len(rows) == 1 and rows[0][:3] == ("system-cli", "agent.grant", "w")
    assert json.loads(rows[0][3])["scopes"] == ["hub:goals", "hub:tasks"]
    again = runner.invoke(app, ["agent", "grant", "w", "hub:goals", "--db", db])
    assert again.exit_code == 0 and "nothing to change" in again.output
    assert len(audits(db)) == 1  # no second audit row for a no-op


def test_grant_refuses_outside_the_tier_ceiling_with_exit_2(tmp_path):
    db = setup(tmp_path, tier="public", scopes="hub:read")
    before = held(db)
    r = runner.invoke(
        app, ["agent", "grant", "w", "hub:goals", "--db", db]
    )  # public cannot hold goals
    assert r.exit_code == 2 and "cannot hold" in r.output
    assert held(db) == before and audits(db) == []
    ext = runner.invoke(app, ["agent", "grant", "w", "admin", "--db", db])
    assert ext.exit_code == 2 and held(db) == before
    # positive control: the same scope IS accepted for a tier that may hold it
    ok = setup(tmp_path / "ok")
    assert runner.invoke(app, ["agent", "grant", "w", "hub:goals", "--db", ok]).exit_code == 0


def test_grant_refuses_unknown_scope_unknown_agent_and_empty(tmp_path):
    db = setup(tmp_path)
    assert runner.invoke(app, ["agent", "grant", "w", "hub:nope", "--db", db]).exit_code == 2
    assert runner.invoke(app, ["agent", "grant", "ghost", "hub:goals", "--db", db]).exit_code == 2
    assert runner.invoke(app, ["agent", "grant", "w", " , ", "--db", db]).exit_code == 2


def test_revoke_scope_removes_audits_and_is_idempotent(tmp_path):
    db = setup(tmp_path, scopes="hub:read,hub:send,hub:goals")
    r = runner.invoke(app, ["agent", "revoke-scope", "w", "hub:goals", "--db", db])
    assert r.exit_code == 0 and "hub:goals" not in held(db) and "hub:send" in held(db)
    assert audits(db)[0][1] == "agent.revoke_scope"
    again = runner.invoke(app, ["agent", "revoke-scope", "w", "hub:goals", "--db", db])
    assert again.exit_code == 0 and len(audits(db)) == 1


def test_owner_cannot_lose_admin_and_revoked_agent_is_refused(tmp_path):
    db = setup(tmp_path)
    r = runner.invoke(app, ["agent", "revoke-scope", "ayman", "admin", "--db", db])
    assert r.exit_code == 2 and "admin" in held(db, "ayman")
    runner.invoke(app, ["agent", "revoke", "w", "--db", db])
    assert runner.invoke(app, ["agent", "grant", "w", "hub:goals", "--db", db]).exit_code == 2


def test_the_owner_token_gets_hub_goals_and_the_change_applies_to_its_live_token(tmp_path):
    """The real case: an owner created before hub:goals existed. Scopes sit on the agent row, so the
    existing token is covered at once (no reissue)."""
    db = setup(tmp_path)
    c = sqlite3.connect(db)
    old = sorted(held(db, "ayman") - {"hub:goals"})
    c.execute("UPDATE agents SET scopes=? WHERE id='ayman'", (json.dumps(old),))
    c.commit()
    c.close()
    assert "hub:goals" not in held(db, "ayman")
    assert runner.invoke(app, ["agent", "grant", "ayman", "hub:goals", "--db", db]).exit_code == 0
    assert "hub:goals" in held(db, "ayman")


def test_no_default_set_holds_a_scope_only_the_owner_gives(tmp_path):
    db = str(tmp_path / "d" / "hub.db")
    assert runner.invoke(app, ["init", "--db", db]).exit_code == 0
    r = runner.invoke(
        app, ["agent", "create", "w", "--kind", "claude_app", "--tier", "public", "--db", db]
    )
    assert r.exit_code == 0, r.output
    assert held(db) and not held(db) & sc.BY_OWNER_ONLY
    assert sc.BY_OWNER_ONLY <= sc.TIER_MAX_SCOPES["public"]  # or the line above proves nothing
    assert not set(register.default_scopes("public")) & sc.BY_OWNER_ONLY


def test_the_owners_view_is_granted_only_after_the_sign_ins_were_listed(tmp_path):
    db = setup(tmp_path, tier="public")
    first = runner.invoke(app, ["agent", "grant", "w", "hub:owner_view", "--db", db])
    assert first.exit_code == 2 and "live sign-ins of w" in first.output, first.output
    assert "hub:owner_view" not in held(db)
    again = runner.invoke(app, ["agent", "grant", "w", "hub:owner_view", "--yes", "--db", db])
    assert again.exit_code == 0 and "hub:owner_view" in held(db), again.output
