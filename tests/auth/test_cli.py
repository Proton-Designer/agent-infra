from typer.testing import CliRunner

from hub.cli import app

runner = CliRunner()


def test_cli_flow(tmp_path):
    db = str(tmp_path / "d" / "hub.db")
    r = runner.invoke(app, ["init", "--db", db])
    assert r.exit_code == 0 and "ahk_" in r.output and "shown once" in r.output
    again = runner.invoke(app, ["init", "--db", db])
    assert again.exit_code == 1 and "ahk_" not in again.output
    c = runner.invoke(
        app, ["agent", "create", "duet", "--kind", "claude_app", "--tier", "public", "--db", db]
    )
    assert c.exit_code == 0 and "ahk_" in c.output
    ls = runner.invoke(app, ["agent", "list", "--db", db])
    assert "duet" in ls.output and "ayman" in ls.output
    rot = runner.invoke(app, ["token", "rotate", "duet", "--db", db])
    assert rot.exit_code == 0 and "ahk_" in rot.output
    rv = runner.invoke(app, ["agent", "revoke", "duet", "--db", db])
    assert (
        rv.exit_code == 0 and "duet" not in runner.invoke(app, ["agent", "list", "--db", db]).output
    )
    bad = runner.invoke(app, ["agent", "revoke", "ayman", "--db", db])
    assert bad.exit_code == 1
