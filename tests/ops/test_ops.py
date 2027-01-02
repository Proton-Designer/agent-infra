"""Production tooling: plist rendering, secret checks, service wiring, backups, prod.sh dry run."""

from __future__ import annotations

import os
import plistlib
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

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
from ops.paths import ALL_UNITS, Layout, layout
from ops.render import RenderError, render, validate
from tests.launchd_lib import plist_is_valid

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
    # START-CHAIN I9: the deploy folder's own Python, no uv above a service or the backup
    assert pl["ProgramArguments"][0] == f"{REPO}/.venv/bin/python"
    assert "/opt/homebrew/bin/uv" not in pl["ProgramArguments"]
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
        assert pl["StartCalendarInterval"] == {"Minute": 15} and pl["RunAtLoad"] is False  # hourly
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
    for unit in ALL_UNITS:
        f = tmp_path / f"{unit}.plist"
        f.write_bytes(
            render(unit, repo=REPO, uv="/usr/bin/uv", lay=lay_for(tmp_path), path_env=PATH_ENV)
        )
        assert plist_is_valid(f)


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
    assert load_prod_env(secret(tmp_path / "flag.env", "HUB_CHAT_KEYS=1\n")) == {
        "HUB_CHAT_KEYS": "1"
    }  # an on/off flag, not a secret
    with pytest.raises(ConfigError, match="secret"):
        load_prod_env(
            secret(tmp_path / "bad2.env", "HUB_CHAT_KEYS=ck_live_abc\n")
        )  # a real-looking value still trips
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
    # brain-mcp lists the findings the indexer wrote: both must name the same state db
    assert {
        service_env(n, lay, site)["BRAIN_STATE_PATH"] for n in ("brain-mcp", "brain-indexer")
    } == {str(lay.indexer_db)}
    assert set(env) - {"PATH", "HOME", "LANG", "TMPDIR", "USER", "PYTHONPATH"} <= set(site) | {
        "HUB_BRAIN_MCP_URL",
        "HUB_BRAIN_SERVICE_TOKEN_FILE",
    } | {"HUB_HOST", "HUB_PORT", "HUB_DB_PATH"}
    assert "ANTHROPIC_API_KEY" not in env  # nothing inherited beyond the base list
    assert env["PATH"].split(os.pathsep)[0] == os.path.dirname(sys.executable)  # as `uv run` had it
    for name in ("hub", "brain-mcp"):
        a = argv(name, "/x/.venv/bin/python")
        assert a[:2] == ["/x/.venv/bin/python", "-m"]
        assert a[a.index("--host") + 1] == "127.0.0.1"
    assert argv("brain-indexer", "/x/python") == ["/x/python", "-m", "brain", "run"]
    assert service_env("brain-indexer", lay, {})["BRAIN_HEALTHZ_HOST"] == "127.0.0.1"


def test_the_brain_indexer_gets_its_hub_token_path_when_the_file_exists(tmp_path):
    """SELFCHECKS: without it the nightly and the indexer could tell nobody anything. The path only, never the value."""
    lay = lay_for(tmp_path)
    site = {"BRAIN_HUB_TOKEN_FILE": "", "BRAIN_HUB_URL": ""}
    assert service_env("brain-indexer", lay, site)["BRAIN_HUB_TOKEN_FILE"] == ""
    tok = secret(lay.secrets / "brain_indexer_hub_token", "not-a-real-token")
    env = service_env("brain-indexer", lay, site)
    assert env["BRAIN_HUB_TOKEN_FILE"] == str(tok)
    assert env["BRAIN_HUB_URL"] == "http://127.0.0.1:8700"
    assert "not-a-real-token" not in env.values()
    assert "BRAIN_HUB_TOKEN_FILE" not in service_env("hub", lay, {})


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


def _named(dest: Path, *stamps: datetime) -> None:
    dest.mkdir(exist_ok=True)
    for t in stamps:
        (dest / f"hub-{t:%Y%m%dT%H%M%SZ}.db").write_text("x")


def _stays(dest: Path) -> list[str]:
    return sorted(p.name for p in dest.iterdir() if bk.PATTERN.match(p.name))


def test_a_day_of_many_deploys_does_not_push_the_older_nights_out(tmp_path):
    now = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
    nights = [datetime(2026, 12, d, 18, 0, tzinfo=UTC) for d in range(1, 20)]
    deploys = [now - timedelta(minutes=10 * i) for i in range(12)]
    _named(tmp_path / "b", *nights, *deploys)
    bk.rotate(tmp_path / "b", now=now)
    want = sorted(nights[-13:] + deploys[:6])  # today's newest is one of the six and its day's copy
    assert _stays(tmp_path / "b") == [f"hub-{t:%Y%m%dT%H%M%SZ}.db" for t in want]
    assert bk.rotate(tmp_path / "b", now=now) == []  # a second pass takes nothing more


def test_a_wrong_clock_costs_no_backup(tmp_path):
    now = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
    nights = [now - timedelta(days=i) for i in range(14)]
    ahead = [now + timedelta(days=400 + i) for i in range(8)]  # made while the clock was wrong
    _named(tmp_path / "b", *nights, *ahead)
    (tmp_path / "b" / "hub-20269999T999999Z.db").write_text("x")  # digits, but no date
    assert bk.rotate(tmp_path / "b", now=now) == []
    for p in ahead:
        (tmp_path / "b" / f"hub-{p:%Y%m%dT%H%M%SZ}.db").unlink()
    for wrong in (datetime(2001, 1, 1, tzinfo=UTC), datetime(2040, 1, 1, tzinfo=UTC)):
        assert bk.rotate(tmp_path / "b", now=wrong) == []


def test_few_backups_all_stay(tmp_path):
    now = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
    _named(tmp_path / "b", *[now - timedelta(minutes=i) for i in range(6)])
    assert bk.rotate(tmp_path / "b", now=now) == []


def test_a_full_disk_stops_the_backup_and_the_logs_still_rotate(tmp_path, monkeypatch, capsys):
    lay = lay_for(tmp_path)
    monkeypatch.setenv("AGENT_INFRA_DATA", str(lay.data))
    monkeypatch.setenv("AGENT_INFRA_LOGS", str(lay.logs))
    make_db(lay.hub_db)
    lay.logs.mkdir(parents=True, exist_ok=True)
    (lay.logs / "hub.log").write_bytes(b"x" * (11 * 1024 * 1024))
    size = lay.hub_db.stat().st_size
    room = SimpleNamespace(free=2 * size - 1)
    monkeypatch.setattr(bk.shutil, "disk_usage", lambda path: room)
    assert ops_main(["backup"]) == 1
    assert "not enough disk space" in capsys.readouterr().err
    assert _stays(lay.backups) == [] and (lay.logs / "hub.log").stat().st_size == 0
    room.free = 2 * size
    assert ops_main(["backup"]) == 0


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
    venv = REPO / ".venv"
    if not (venv / "bin" / "python").exists():
        pytest.skip("needs an existing .venv (a dry run never creates one)")
    before = (venv.stat().st_mtime_ns, (REPO / "uv.lock").stat().st_mtime_ns)
    r = run_prod(tmp_path, "install", "--dry-run")
    assert r.returncode == 0, r.stderr
    outs = [p for p in tmp_path.iterdir() if p.name.startswith("agent-infra-dry-run.")]
    assert len(outs) == 1  # a fresh mktemp dir, not a predictable path
    assert sorted(p.name for p in outs[0].iterdir()) == sorted(
        f"com.agent-infra.{u}.plist" for u in ALL_UNITS
    )
    assert "would NOT start yet" in r.stdout  # secrets missing: it says so
    assert (
        not (tmp_path / "data").exists()
        and not (tmp_path / "agents").exists()
        and not (tmp_path / "logs").exists()
    )
    assert (
        venv.stat().st_mtime_ns,
        (REPO / "uv.lock").stat().st_mtime_ns,
    ) == before  # .venv and lock untouched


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


# ----------------------------------------------------------------------------- eng1's review fixes
def test_backup_keep_must_be_at_least_one_and_the_newest_is_never_deleted(
    tmp_path, monkeypatch, capsys
):
    lay = lay_for(tmp_path)
    monkeypatch.setenv("AGENT_INFRA_DATA", str(lay.data))
    make_db(lay.hub_db, 3)
    t0 = datetime(2026, 11, 1, 3, 15, tzinfo=UTC)
    for i in range(3):
        bk.backup_sqlite(lay.hub_db, lay.backups, now=t0 + timedelta(days=i))
    for bad in ("0", "-3"):
        with pytest.raises(SystemExit) as e:
            ops_main(["backup", "--keep", bad])
        assert e.value.code == 2
    assert len(list(lay.backups.iterdir())) == 3  # nothing was touched
    assert bk.rotate(lay.backups, keep=0) and bk.rotate(lay.backups, keep=-5) == []
    left = [p.name for p in lay.backups.iterdir() if bk.PATTERN.match(p.name)]
    assert left == ["hub-20261103T031500Z.db"]  # the newest survives even keep=0


def test_stale_partials_are_cleaned_and_restore_check_is_one_command(tmp_path, capsys):
    src, dest = tmp_path / "hub.db", tmp_path / "b"
    make_db(src, 4)
    bk.backup_sqlite(src, dest, now=datetime(2026, 11, 1, tzinfo=UTC))
    old, fresh = dest / ".hub-x.db.partial", dest / ".hub-y.db.partial"
    old.write_text("x")
    fresh.write_text("y")
    os.utime(old, (1, 1))
    bk.rotate(dest)
    assert not old.exists() and fresh.exists()  # a day-old partial goes, a running one stays
    counts = bk.restore_check(next(p for p in dest.iterdir() if bk.PATTERN.match(p.name)))
    assert counts["agents"] == -1 and set(counts) == {
        "agents",
        "rooms",
        "messages",
        "tokens",
        "audit_log",
    }
    (dest / "bad.db").write_text("not sqlite")
    with pytest.raises((bk.BackupError, sqlite3.DatabaseError)):
        bk.restore_check(dest / "bad.db")
    sp = tmp_path / "with space" / "h#?.db"  # URI escaping
    make_db(sp, 2)
    assert bk.backup_sqlite(sp, dest, now=datetime(2026, 11, 2, tzinfo=UTC))


def test_logs_rotate_by_copy_truncate_keeping_five(tmp_path):
    from ops.logs import rotate_logs

    logs = tmp_path / "logs"
    logs.mkdir()
    big = logs / "hub.log"
    for n in range(7):
        big.write_text(f"gen{n}" * 100)
        assert rotate_logs(logs, max_bytes=100) == ["hub.log"]
        assert big.stat().st_size == 0
    assert sorted(p.name for p in logs.iterdir()) == [
        "hub.log",
        "hub.log.1",
        "hub.log.2",
        "hub.log.3",
        "hub.log.4",
        "hub.log.5",
    ]
    assert (logs / "hub.log.1").read_text().startswith("gen6")
    big.write_text("tiny")
    assert rotate_logs(logs, max_bytes=100) == []  # small files are left alone


def test_listening_socket_audit_flags_anything_beyond_loopback():
    from ops.health import audit_listeners, parse_lsof

    good = (
        "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
        "java 1 u 9u IPv4 0x1 0t0 TCP 127.0.0.1:7687 (LISTEN)\n"
        "python 2 u 5u IPv4 0x2 0t0 TCP 127.0.0.1:8700 (LISTEN)\n"
        "python 3 u 5u IPv6 0x3 0t0 TCP [::1]:8710 (LISTEN)\n"
        "node 4 u 5u IPv4 0x4 0t0 TCP *:3000 (LISTEN)\n"  # not an audited port
    )
    assert parse_lsof(good)[0] == ("127.0.0.1", 7687)
    ok = audit_listeners(good)
    assert len(ok) == 1 and ok[0].ok
    bad = (
        good
        + "java 1 u 10u IPv4 0x5 0t0 TCP *:7474 (LISTEN)\npython 2 u 6u IPv4 0x6 0t0 TCP 192.168.1.5:8720 (LISTEN)\n"
    )
    res = audit_listeners(bad)
    assert {h.name for h in res} == {"listen:7474", "listen:8720"} and not any(h.ok for h in res)


def test_services_run_in_the_data_dir_without_a_dev_env_and_see_only_their_own_settings(
    tmp_path, monkeypatch, capsys
):
    lay = lay_for(tmp_path)
    monkeypatch.setenv("AGENT_INFRA_DATA", str(lay.data))
    monkeypatch.setenv("AGENT_INFRA_UV", "/usr/bin/uv")
    lay.hub_db.parent.mkdir(parents=True)
    lay.hub_db.write_text("x")
    env = service_env(
        "hub", lay, {"HUB_WAKE_TIMEZONE": "UTC", "BRAIN_ROOT_FOLDER_ID": "abc", "NEO4J_USER": "x"}
    )
    assert (
        env["PYTHONPATH"] == str(REPO)
        and "BRAIN_ROOT_FOLDER_ID" not in env
        and "NEO4J_USER" not in env
    )
    assert ops_main(["run", "hub", "--dry-run"]) == 0
    assert f"cwd={lay.data}" in capsys.readouterr().out  # the data dir, never the repo
    (lay.data / ".env").write_text(
        "HUB_PUBLIC_ENABLED=true\n"
    )  # a stray .env there would be loaded: refused
    assert ops_main(["run", "hub", "--dry-run"]) == EX_CONFIG
    assert ".env exists" in capsys.readouterr().err
    # control: the repo-root .env mechanism is real (pydantic reads ./.env), which is why the cwd matters
    import subprocess as sp

    probe = "from brain.mcp.config import BrainMcpSettings as S; print(S().neo4j_user)"
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    (cwd / ".env").write_text("BRAIN_NEO4J_USER=from-dotenv\n")
    env_ = {**os.environ, "PYTHONPATH": str(REPO)}
    env_.pop("BRAIN_NEO4J_USER", None)
    assert (
        sp.run(
            [sys_executable(), "-c", probe], cwd=cwd, env=env_, capture_output=True, text=True
        ).stdout.strip()
        == "from-dotenv"
    )
    clean = tmp_path / "clean"
    clean.mkdir()
    assert (
        sp.run(
            [sys_executable(), "-c", probe], cwd=clean, env=env_, capture_output=True, text=True
        ).stdout.strip()
        == "neo4j"
    )


def sys_executable() -> str:
    import sys

    return sys.executable


def test_prod_env_rejects_auth_pass_and_key_names_and_a_config_failure_backs_off(
    tmp_path, monkeypatch
):
    for bad in ("NEO4J_AUTH=neo4j/hunter2\n", "BRAIN_DB_PASS=x\n", "HUB_SIGNING_KEY=abc\n"):
        with pytest.raises(ConfigError, match="secret"):
            load_prod_env(secret(tmp_path / "bad.env", bad))
    assert load_prod_env(secret(tmp_path / "ok.env", "BRAIN_GOOGLE_SA_KEY_FILE=/x/key.json\n"))
    lay = lay_for(tmp_path)
    monkeypatch.setenv("AGENT_INFRA_DATA", str(lay.data))
    monkeypatch.setenv("AGENT_INFRA_UV", "/usr/bin/uv")
    monkeypatch.setenv("AGENT_INFRA_FAIL_SLEEP", "0.4")
    import time

    t0 = time.monotonic()
    assert ops_main(["run", "brain-mcp"]) == EX_CONFIG  # secrets missing: refuses, after sleeping
    assert time.monotonic() - t0 >= 0.4


def test_install_checks_before_it_stops_anything_and_only_chmods_directories_it_created(tmp_path):
    src = (REPO / "scripts" / "prod.sh").read_text()
    install = src[src.index("  install)") : src.index("  uninstall)")]
    assert install.index("ops check") < install.index("launchd_reload")  # the check comes first
    assert "/tmp/.prod" not in src and "mktemp -d" in src
    # mkdir_private: an existing directory is checked, never chmod-ed
    fn = src[src.index("mkdir_private() {") : src.index("mkdirs() {")]
    loose = tmp_path / "loose"
    loose.mkdir()
    os.chmod(loose, 0o755)
    lib = f'. "{REPO}/integrations/launchd/lib.sh"'  # prod.sh sources it: file_mode
    script = f'{lib}\ndie() {{ echo "$*" >&2; exit 1; }}\n{fn}\nmkdir_private "{loose}"'
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert r.returncode == 1 and "mode 755" in r.stderr and (loose.stat().st_mode & 0o777) == 0o755
    new = tmp_path / "fresh"
    r = subprocess.run(
        ["bash", "-c", f'die() {{ exit 1; }}\n{fn}\nmkdir_private "{new}"'],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0 and (new.stat().st_mode & 0o777) == 0o700


def test_ops_brain_runs_the_brain_cli_with_the_production_env(tmp_path, monkeypatch, capsys):
    import ops.__main__ as om

    lay = lay_for(tmp_path)
    monkeypatch.setenv("AGENT_INFRA_DATA", str(lay.data))
    monkeypatch.setenv("AGENT_INFRA_UV", "/usr/bin/uv")
    assert ops_main(["brain", "--dry-run", "status"]) == EX_CONFIG  # same checks as brain-indexer
    assert "refusing to run" in capsys.readouterr().err
    secret(lay.secrets / "neo4j_password", "SUPERSECRETPW")
    sa = tmp_path / "sa.json"
    secret(sa, "{}")
    secret(
        lay.prod_env,
        f"BRAIN_ROOT_FOLDER_ID=abc\nBRAIN_EMBEDDINGS=ollama\nBRAIN_GOOGLE_SA_KEY_FILE={sa}\n",
    )
    assert ops_main(["brain", "--dry-run", "rebuild"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].endswith("python -m brain rebuild") and f"cwd={lay.data}" in out
    assert "brain run" not in out.splitlines()[0]  # the service's own `run` is not appended
    # real exec: production env (embeddings flag, state path), cwd = data dir, no healthz port clash
    seen = {}
    monkeypatch.setattr(om.os, "execve", lambda path, a, env: seen.update(a=a, env=env))
    monkeypatch.setattr(om.os, "chdir", lambda d: seen.update(cwd=str(d)))
    monkeypatch.setattr(om, "_indexer_running", lambda: False)
    ops_main(["brain", "rebuild"])
    assert seen["a"][-3:] == ["-m", "brain", "rebuild"] and seen["cwd"] == str(lay.data)
    assert seen["env"]["BRAIN_EMBEDDINGS"] == "ollama" and "BRAIN_STATE_PATH" in seen["env"]
    assert "BRAIN_HEALTHZ_PORT" not in seen["env"] and "ANTHROPIC_API_KEY" not in seen["env"]
    # a rebuild is refused while the indexer is running; read-only commands are not
    seen.clear()
    monkeypatch.setattr(om, "_indexer_running", lambda: True)
    assert ops_main(["brain", "rebuild"]) == 1 and not seen
    assert "indexer is running" in capsys.readouterr().err
    ops_main(["brain", "rebuild", "--diff"])  # reads only: runs beside the indexer
    assert seen["a"][-3:] == ["brain", "rebuild", "--diff"]
    seen.clear()
    assert ops_main(["brain", "wipe", "--yes", "--diff"]) == 1 and not seen
    capsys.readouterr()
    assert (
        ops_main(["brain", "wipe", "--yes"]) == 1 and not seen
    )  # a wipe is just as destructive (eng3 S2)
    assert "would NOT refill" in capsys.readouterr().err
    ops_main(["brain", "counts"])  # read-only: allowed while the indexer runs
    assert seen["a"][-1] == "counts"
    seen.clear()
    monkeypatch.setattr(om, "_indexer_running", lambda: False)
    ops_main(["brain", "wipe", "--yes"])
    assert seen["a"][-3:] == ["brain", "wipe", "--yes"]
    seen.clear()
    monkeypatch.setattr(om, "_indexer_running", lambda: True)
    ops_main(["brain", "status"])
    assert seen["a"][-1] == "status"


def test_ops_hub_runs_the_admin_cli_with_the_production_settings(tmp_path, monkeypatch, capsys):
    """TASK-127: `prod.sh hub ...` used to start the CLI with DEFAULT settings, so prod.env keys (HUB_BRAIN_DEEN_AGENTS, ...) did
    not apply and `sync-brain-scopes` stripped deen from the allow-listed connector."""
    import ops.__main__ as om

    lay = lay_for(tmp_path)
    monkeypatch.setenv("AGENT_INFRA_DATA", str(lay.data))
    monkeypatch.setenv("AGENT_INFRA_UV", "/usr/bin/uv")
    assert ops_main(["hub", "--dry-run", "agent", "list"]) == EX_CONFIG  # no production db yet
    assert "no production database" in capsys.readouterr().err
    lay.hub_db.parent.mkdir(parents=True, exist_ok=True)
    lay.hub_db.write_bytes(b"")
    secret(
        lay.prod_env,
        "HUB_BRAIN_DEEN_AGENTS=oauth-claude-ai-cb7f,spectre\nHUB_OPEN_CONTACT_KINDS=chatgpt\nBRAIN_X=1\n",
    )
    assert ops_main(["hub", "--dry-run", "agent", "sync-brain-scopes", "--dry-run"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert (
        out[0].endswith("python -m hub agent sync-brain-scopes --dry-run")
        and f"cwd={lay.data}" in out[1]
    )
    seen = {}
    monkeypatch.setattr(om.os, "execve", lambda path, a, env: seen.update(a=a, env=env))
    monkeypatch.setattr(om.os, "chdir", lambda d: seen.update(cwd=str(d)))
    ops_main(["hub", "agent", "list"])
    assert seen["a"][-5:] == ["python", "-m", "hub", "agent", "list"]
    env = seen["env"]
    assert (
        env["HUB_BRAIN_DEEN_AGENTS"] == "oauth-claude-ai-cb7f,spectre"
        and env["HUB_OPEN_CONTACT_KINDS"] == "chatgpt"
    )
    assert (
        env["HUB_DB_PATH"] == str(lay.hub_db) and "BRAIN_X" not in env
    )  # the hub's own settings only
    assert seen["cwd"] == str(lay.data)
    # a dev .env in the data dir is refused, like for the services
    (lay.data / ".env").write_text("HUB_BRAIN_DEEN_AGENTS=\n")
    assert ops_main(["hub", "--dry-run", "agent", "list"]) == EX_CONFIG


def test_the_listener_audit_does_not_need_usr_sbin_on_path(monkeypatch):
    """`prod.sh status` said "lsof unavailable" in environments without /usr/sbin on PATH."""
    from ops import health

    ran: list[str] = []

    def run(argv, **kw):
        ran.append(argv[0])
        return type("R", (), {"stdout": ""})()

    monkeypatch.setattr(health.subprocess, "run", run)
    health.audit_listeners()
    if os.path.exists("/usr/sbin/lsof"):
        assert ran == ["/usr/sbin/lsof"]


def test_a_day_of_hourly_copies_leaves_the_deploys_own_where_it_is(tmp_path):
    at = datetime(2027, 1, 2, 16, 5, tzinfo=UTC)
    deploy = tmp_path / f"hub-{at:%Y%m%dT%H%M%SZ}.db"
    deploy.write_bytes(b"x")
    for hour in range(30):
        t = at.replace(minute=15) + timedelta(hours=hour)
        made = tmp_path / f"hub-{t:%Y%m%dT%H%M%SZ}.db"
        made.write_bytes(b"x")
        bk.mark_hourly(made)
        bk.rotate(tmp_path, now=t)
    assert deploy.exists()
    hourly = [p for p in bk.all_of(tmp_path) if p != deploy]
    assert made in hourly and len(hourly) <= bk.KEEP_HOURLY + 2  # the newest three and one a day
    assert {m.name for m in tmp_path.glob("*.hourly")} == {p.name + ".hourly" for p in hourly}


def test_only_the_scheduled_job_marks_its_copy(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_INFRA_DATA", str(tmp_path / "d"))
    monkeypatch.setenv("AGENT_INFRA_LOGS", str(tmp_path / "l"))
    lay = layout()
    lay.hub_db.parent.mkdir(parents=True)
    sqlite3.connect(lay.hub_db).execute("CREATE TABLE t(x)").connection.close()
    assert ops_main(["backup"]) == 0 and not list(lay.backups.glob("*.hourly"))
    assert ops_main(["backup", "--hourly"]) == 0 and len(list(lay.backups.glob("*.hourly"))) == 1
