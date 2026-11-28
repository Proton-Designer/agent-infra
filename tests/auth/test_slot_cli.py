"""`hub slot create|list` (ROLE-CLI): cloud-agent slots from the Mini; audited as system-cli, exit 2 on SlotError."""

import json
import sqlite3

import pytest
from typer.testing import CliRunner

from hub import cli
from hub.config import Settings

runner = CliRunner()


@pytest.fixture
def origin(monkeypatch):
    """The settings the CLI sees, whatever this machine's environment says."""

    def use(base):
        monkeypatch.setattr(cli, "get_settings", lambda: Settings(public_base_url=base))

    use("https://mini.example.ts.net")
    return use


def run(db, *args):
    return runner.invoke(cli.app, [*args, "--db", db])


def setup(tmp_path):
    db = str(tmp_path / "d" / "hub.db")
    assert run(db, "init").exit_code == 0
    return db


def rows(db, sql):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql).fetchall()
    finally:
        c.close()


def audits(db):
    got = rows(
        db, "SELECT agent_id, target, detail FROM audit_log WHERE action='cloud_slot.create'"
    )
    return [(a, b, json.loads(c)["kind"]) for a, b, c in got]


def test_create_prints_the_connector_url_and_list_shows_it(tmp_path, origin):
    db = setup(tmp_path)
    assert "no cloud-agent slots" in run(db, "slot", "list").output
    r = run(db, "slot", "create", "Research Chat")
    assert r.exit_code == 0, r.output
    assert "https://mini.example.ts.net/a/research-chat/mcp" in r.output
    assert "HUB_PUBLIC_BASE_URL" not in r.output
    assert run(db, "slot", "create", "Gem", "--kind", "gemini").exit_code == 0
    assert audits(db) == [
        ("system-cli", "research-chat", "claude_app"),
        ("system-cli", "gem", "gemini"),
    ]
    listed = run(db, "slot", "list").output
    assert "https://mini.example.ts.net/a/research-chat/mcp" in listed
    assert "not signed in yet" in listed and "gemini" in listed


def test_without_a_public_origin_the_path_is_printed_and_says_why(tmp_path, origin):
    origin("")
    db = setup(tmp_path)
    r = run(db, "slot", "create", "duet")
    assert r.exit_code == 0 and "connector URL: /a/duet/mcp" in r.output, r.output
    assert "HUB_PUBLIC_BASE_URL is not set" in r.output


def test_refusals_exit_2_and_write_nothing_more(tmp_path, origin):
    db = setup(tmp_path)
    assert run(db, "slot", "create", "duet").exit_code == 0
    for args, why in (
        (("duet",), "already exists"),
        (("Other", "--kind", "voice"), "unknown kind"),
        (("   ",), "give the cloud agent a name"),
        (("brain",), "the name needs"),
    ):
        r = run(db, "slot", "create", *args)
        assert r.exit_code == 2 and why in r.output, (args, r.output)
    assert rows(db, "SELECT slug FROM cloud_slots") == [("duet",)]
    assert len(audits(db)) == 1
