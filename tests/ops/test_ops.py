"""Production tooling: plist rendering, secret checks, service wiring, backups, prod.sh dry run."""

from __future__ import annotations

import os
import plistlib
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ops import backup as bk
from ops.__main__ import main as ops_main
from ops.config import (
    EX_CONFIG,
    ConfigError,
    argv,
    check_service,
    load_prod_env,
    service_env,
)
from ops.paths import ALL_UNITS, Layout
from ops.render import RenderError, render, validate

REPO = Path(__file__).resolve().parent.parent.parent
PATH_ENV = "/opt/homebrew/bin:/usr/bin:/bin"


def lay_for(tmp: Path) -> Layout:
    return Layout(home=tmp, data=tmp / "data", logs=tmp / "logs", agents=tmp / "agents")


def secret(p: Path, text: str = "s3cret", mode: int = 0o600) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    os.chmod(p, mode)
    return p


# ----------------------------------------------------------------------------- plists
@pytest.mark.parametrize("unit", ALL_UNITS)
def test_rendered_plists_are_absolute_loopback_and_secret_free(tmp_path, unit):
    lay = lay_for(tmp_path)
    data = render(unit, repo=REPO, uv="/opt/homebrew/bin/uv", lay=lay, path_env=PATH_ENV)
    pl = plistlib.loads(data)
    assert pl["Label"] == f"com.agent-infra.{unit}"
    assert pl["ProgramArguments"][0] == "/opt/homebrew/bin/uv"
    assert pl["WorkingDirectory"] == str(REPO)
    assert pl["StandardOutPath"].startswith(str(lay.logs)) and pl["StandardErrorPath"].startswith(
        "/"
    )
    assert set(pl["EnvironmentVariables"]) == {
        "AGENT_INFRA_DATA",
        "PATH",
    }  # nothing else, no secrets
    text = data.decode()
    assert "0.0.0.0" not in text and "__" not in text
    if unit == "backup":
        assert pl["StartCalendarInterval"] == {"Hour": 3, "Minute": 15} and pl["RunAtLoad"] is False
    else:
        assert pl["RunAtLoad"] is True and pl["KeepAlive"] is True and pl["ThrottleInterval"] >= 10
        assert pl["ProgramArguments"][-3:] == ["ops", "run", unit]


def test_validate_rejects_unsafe_plists(tmp_path):
    good = render("hub", repo=REPO, uv="/usr/bin/uv", lay=lay_for(tmp_path), path_env=PATH_ENV)
    pl = plistlib.loads(good)
    bad_env = {
        **pl,
        "EnvironmentVariables": {**pl["EnvironmentVariables"], "HUB_ADMIN_TOKEN": "ahk_x"},
    }
    with pytest.raises(RenderError, match="secret"):
        validate("hub", plistlib.dumps(bad_env))
    with pytest.raises(RenderError, match="secret"):  # the value alone is enough
        validate("hub", plistlib.dumps({**pl, "EnvironmentVariables": {"X": "my password"}}))
    wide = {**pl, "ProgramArguments": [*pl["ProgramArguments"], "--host", "0.0.0.0"]}
    with pytest.raises(RenderError, match="127.0.0.1"):
        validate("hub", plistlib.dumps(wide))
    with pytest.raises(RenderError, match="RunAtLoad"):
        validate("hub", plistlib.dumps({**pl, "KeepAlive": False}))
    with pytest.raises(RenderError, match="absolute"):
        validate("hub", plistlib.dumps({**pl, "WorkingDirectory": "relative/path"}))
    with pytest.raises(RenderError, match="placeholder"):
        validate("hub", good.replace(b"com.agent-infra.hub", b"__LABEL__", 1))
    with pytest.raises(RenderError, match="absolute"):
        render("hub", repo=REPO, uv="uv", lay=lay_for(tmp_path), path_env=PATH_ENV)


def test_plutil_accepts_the_rendered_plists(tmp_path):
    if subprocess.run(["which", "plutil"], capture_output=True).returncode != 0:
        pytest.skip("plutil only on macOS")
    for unit in ALL_UNITS:
        f = tmp_path / f"{unit}.plist"
        f.write_bytes(
            render(unit, repo=REPO, uv="/usr/bin/uv", lay=lay_for(tmp_path), path_env=PATH_ENV)
        )
        assert subprocess.run(["plutil", "-lint", str(f)], capture_output=True).returncode == 0


# ----------------------------------------------------------------------------- secrets and config
def test_prod_env_takes_only_site_settings_never_secrets(tmp_path):
    f = secret(
        tmp_path / "prod.env",
        "# site\nHUB_MCP_ALLOWED_HOSTS=mini.ts.net\nBRAIN_ROOT_FOLDER_ID='abc'\nHUB_PUBLIC_ENABLED=true\n",
    )
    assert load_prod_env(f) == {
        "HUB_MCP_ALLOWED_HOSTS": "mini.ts.net",
        "BRAIN_ROOT_FOLDER_ID": "abc",
        "HUB_PUBLIC_ENABLED": "true",
    }
    assert load_prod_env(tmp_path / "absent.env") == {}
    for bad, why in (
        ("BRAIN_NEO4J_PASSWORD=hunter2\n", "secret"),
        ("HUB_ADMIN_TOKEN=ahk_x\n", "secret"),
        ("PATH=/evil\n", "expected"),
        ("garbage\n", "expected"),
    ):
        with pytest.raises(ConfigError, match=why):
            load_prod_env(secret(tmp_path / "bad.env", bad))
    assert load_prod_env(
        secret(tmp_path / "ok.env", "BRAIN_NEO4J_PASSWORD_FILE=/x/y\n")
    )  # *_FILE is a path
    with pytest.raises(ConfigError, match="0600"):
        load_prod_env(secret(tmp_path / "loose.env", "HUB_X=1\n", 0o644))


def test_services_refuse_to_start_without_their_secrets(tmp_path):
    lay = lay_for(tmp_path)
    kc = lambda s, a: False  # noqa: E731
    nogoogle = tmp_path / "none.json"
    assert "hub database missing" in " ".join(check_service("hub", lay, {}))
    lay.hub_db.parent.mkdir(parents=True)
    lay.hub_db.write_text("x")
    assert check_service("hub", lay, {}) == []
    p = check_service("brain-mcp", lay, {})
    assert len(p) == 2 and "service token" in p[0] and "Neo4j password" in p[1]
    secret(lay.secrets / "brain_service_token", "t")
    secret(lay.secrets / "neo4j_password", "p", 0o644)  # loose
    assert "0600" in " ".join(check_service("brain-mcp", lay, {}))
    os.chmod(lay.secrets / "neo4j_password", 0o600)
    assert check_service("brain-mcp", lay, {}) == []
    link = lay.secrets / "linked"
    link.symlink_to(lay.secrets / "neo4j_password")  # a symlinked secret is refused
    from ops.config import secure_file

    assert secure_file(link) == "not a regular file"
    # the indexer also needs the Drive folder id and Google credentials (NU-3 / NU-7)
    p = check_service(
        "brain-indexer",
        lay,
        {},
        keychain=kc,
        google_token_file=nogoogle,
        service_account_file=tmp_path / "nosa.json",
    )
    assert any("BRAIN_ROOT_FOLDER_ID" in x for x in p) and any("NU-7" in x for x in p)
    ok = check_service(
        "brain-indexer",
        lay,
        {"BRAIN_ROOT_FOLDER_ID": "abc"},
        keychain=lambda s, a: True,
        google_token_file=nogoogle,
    )
    assert ok == []
    sa = secret(
        tmp_path / "sa.json", "{}"
    )  # the service-account key alone is a valid Drive credential
    rid = {"BRAIN_ROOT_FOLDER_ID": "abc"}
    assert (
        check_service(
            "brain-indexer",
            lay,
            rid,
            keychain=kc,
            google_token_file=nogoogle,
            service_account_file=sa,
        )
        == []
    )
    os.chmod(sa, 0o644)  # ...but only as a private regular file
    assert check_service(
        "brain-indexer", lay, rid, keychain=kc, google_token_file=nogoogle, service_account_file=sa
    )
    tokfile = secret(tmp_path / "tok.json", "{}")
    assert (
        check_service(
            "brain-indexer",
            lay,
            {"BRAIN_ROOT_FOLDER_ID": "abc"},
            keychain=kc,
            google_token_file=tokfile,
        )
        == []
    )


def test_service_wiring_cannot_be_overridden_and_binds_loopback(tmp_path):
    lay = lay_for(tmp_path)
    site = {
        "HUB_HOST": "0.0.0.0",
        "BRAIN_HOST": "0.0.0.0",
        "HUB_PORT": "9",
        "HUB_DB_PATH": "/etc/evil.db",
        "HUB_PUBLIC_ENABLED": "true",
    }
    env = service_env("hub", lay, site)
    assert (
        env["HUB_HOST"] == "127.0.0.1"
        and env["HUB_PORT"] == "8700"
        and env["HUB_DB_PATH"] == str(lay.hub_db)
    )
    assert env["HUB_PUBLIC_ENABLED"] == "true"  # site settings that are not wiring pass through
    assert service_env("brain-mcp", lay, site)["BRAIN_HOST"] == "127.0.0.1"
    assert set(env) - {"PATH", "HOME", "LANG", "TMPDIR", "USER"} <= set(site) | {
        "HUB_BRAIN_MCP_URL",
        "HUB_BRAIN_SERVICE_TOKEN_FILE",
    } | {"HUB_HOST", "HUB_PORT", "HUB_DB_PATH"}
    assert "ANTHROPIC_API_KEY" not in env  # nothing inherited beyond the base list
    for name in ("hub", "brain-mcp"):
        a = argv(name, "/usr/bin/uv")
        assert a[a.index("--host") + 1] == "127.0.0.1"
    assert argv("brain-indexer", "/usr/bin/uv")[-3:] == ["-m", "brain", "run"]
    assert service_env("brain-indexer", lay, {})["BRAIN_HEALTHZ_HOST"] == "127.0.0.1"


def test_ops_run_dry_run_checks_then_prints_without_secrets(tmp_path, monkeypatch, capsys):
    lay = lay_for(tmp_path)
    monkeypatch.setenv("AGENT_INFRA_DATA", str(lay.data))
    monkeypatch.setenv("AGENT_INFRA_UV", "/usr/bin/uv")
    assert ops_main(["run", "brain-mcp", "--dry-run"]) == EX_CONFIG  # refuses: no secrets yet
    assert "refusing to start" in capsys.readouterr().err
    secret(lay.secrets / "brain_service_token", "SUPERSECRETTOKEN")
    secret(lay.secrets / "neo4j_password", "SUPERSECRETPW")
    assert ops_main(["run", "brain-mcp", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "--host 127.0.0.1" in out and "SUPERSECRET" not in out


# ----------------------------------------------------------------------------- backups
def make_db(p: Path, rows: int = 50) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
    c.executemany("INSERT INTO t(v) VALUES (?)", [(f"row{i}",) for i in range(rows)])
    c.commit()
    c.close()


def test_backup_is_consistent_private_verified_and_restorable(tmp_path):
    src, dest = tmp_path / "hub.db", tmp_path / "backups"
    make_db(src)
    live = sqlite3.connect(
        src
    )  # an open connection with an uncheckpointed WAL: the hub's situation
    live.execute("INSERT INTO t(v) VALUES ('in-wal')")
    live.commit()
    out = bk.backup_sqlite(src, dest, now=datetime(2026, 11, 22, 3, 15, tzinfo=UTC))
    live.close()
    assert out.name == "hub-20261122T031500Z.db"
    assert out.stat().st_mode & 0o777 == 0o600 and dest.stat().st_mode & 0o777 == 0o700
    r = sqlite3.connect(out)  # restore drill: the copy opens and has the WAL row
    assert r.execute("SELECT count(*) FROM t").fetchone()[0] == 51
    assert r.execute("SELECT v FROM t WHERE v='in-wal'").fetchone() is not None
    r.close()
    assert [p.name for p in dest.iterdir()] == [out.name]  # no .partial left behind
    with pytest.raises(bk.BackupError):
        bk.backup_sqlite(tmp_path / "nope.db", dest)
    assert not any(p.name.endswith(".partial") for p in dest.iterdir())


def test_rotation_keeps_the_newest_14_and_touches_only_its_own_files(tmp_path):
    src, dest = tmp_path / "hub.db", tmp_path / "b"
    make_db(src, 3)
    t0 = datetime(2026, 11, 1, 3, 15, tzinfo=UTC)
    for i in range(20):
        bk.backup_sqlite(src, dest, now=t0 + timedelta(days=i))
    (dest / "notes.txt").write_text("mine")
    (dest / "hub-latest.db").write_text("not ours")  # does not match the timestamp pattern
    gone = bk.rotate(dest)
    assert len(gone) == 6
    left = sorted(p.name for p in dest.iterdir() if bk.PATTERN.match(p.name))
    assert (
        len(left) == 14
        and left[0] == "hub-20261107T031500Z.db"
        and left[-1] == "hub-20261120T031500Z.db"
    )
    assert (dest / "notes.txt").exists() and (dest / "hub-latest.db").exists()
    assert (bk.latest(dest) or dest).name == "hub-20261120T031500Z.db"
    assert (
        bk.rotate(dest, keep=3)
        and len([p for p in dest.iterdir() if bk.PATTERN.match(p.name)]) == 3
    )


def test_backup_command_end_to_end(tmp_path, monkeypatch, capsys):
    lay = lay_for(tmp_path)
    monkeypatch.setenv("AGENT_INFRA_DATA", str(lay.data))
    assert ops_main(["backup"]) == 1  # no hub.db yet: a clear failure, not a crash
    make_db(lay.hub_db)
    assert ops_main(["backup", "--keep", "2"]) == 0 and "ok" in capsys.readouterr().out
    assert len(list(lay.backups.iterdir())) == 1


# ----------------------------------------------------------------------------- prod.sh
def run_prod(tmp: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("HUB_", "BRAIN_", "AGENT_INFRA"))
    }
    env.update(HOME=str(tmp), AGENT_INFRA_DATA=str(tmp / "data"), AGENT_INFRA_LOGS=str(tmp / "logs"),
               AGENT_INFRA_AGENTS=str(tmp / "agents"), TMPDIR=str(tmp))  # fmt: skip
    return subprocess.run(
        [str(REPO / "scripts" / "prod.sh"), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


def test_prod_sh_dry_run_renders_and_touches_nothing_else(tmp_path):
    r = run_prod(tmp_path, "install", "--dry-run")
    assert r.returncode == 0, r.stderr
    out = tmp_path / "agent-infra-prod-dry-run"
    assert sorted(p.name for p in out.iterdir()) == sorted(
        f"com.agent-infra.{u}.plist" for u in ALL_UNITS
    )
    assert "would NOT start yet" in r.stdout  # secrets missing: it says so
    assert (
        not (tmp_path / "data").exists()
        and not (tmp_path / "agents").exists()
        and not (tmp_path / "logs").exists()
    )


def test_prod_sh_usage_and_input_validation(tmp_path):
    assert subprocess.run(["bash", "-n", str(REPO / "scripts" / "prod.sh")]).returncode == 0
    assert run_prod(tmp_path).returncode == 2  # usage
    r = run_prod(tmp_path, "restart", "../../etc/passwd")
    assert r.returncode != 0 and "service must be one of" in r.stderr
    assert run_prod(tmp_path, "logs", "nonsense").returncode != 0
    src = (REPO / "scripts" / "prod.sh").read_text()
    assert "0.0.0.0" not in src


def test_the_shipped_prod_env_example_loads_and_hub_cli_needs_an_initialised_db(tmp_path):
    ex = REPO / "integrations" / "launchd" / "prod" / "prod.env.example"
    f = tmp_path / "prod.env"
    f.write_text(ex.read_text())
    os.chmod(f, 0o600)
    env = load_prod_env(f)
    assert env["HUB_PUBLIC_ENABLED"] == "false" and env["HUB_EMAIL_BRIDGE"] == "false"
    assert not any(
        k.endswith(("TOKEN", "PASSWORD", "SECRET")) for k in env
    )  # only *_FILE style keys
    r = run_prod(tmp_path, "hub", "agent", "list")
    assert r.returncode != 0 and "run init-hub first" in r.stderr
