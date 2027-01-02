"""`python -m ops <command>`: render | check | run | backup | health | ram | env-check."""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from ops import backup as bk
from ops import dbguard, files_copy, measure, schema_step, versions
from ops import health as hl
from ops import services as sv
from ops.config import (
    EX_CONFIG,
    ConfigError,
    Site,
    argv,
    check_service,
    good_copy,
    load_prod_env,
    load_site,
    service_env,
    set_setting,
    settings_row,
    told,
    use_good,
    write_private,
)
from ops.logs import rotate_logs
from ops.paths import ALL_UNITS, SERVICES, Layout, layout
from ops.render import RenderError, render, without_uv

REPO = Path(__file__).resolve().parent.parent


def _uv() -> str:
    uv = os.environ.get("AGENT_INFRA_UV") or shutil.which("uv")
    if not uv or not uv.startswith("/"):
        sys.exit("uv not found (brew install uv)")
    return uv


def _cli(*module: str) -> list[str]:
    """The prefix of the command-line helpers (`ops hub`, `ops brain`): people and deploys run them, so they keep `uv run` and
    its sync. Only the services start without it (ops/config.argv)."""
    base = [_uv(), "run", "--frozen", "--no-dev", "--project", str(REPO), "python"]
    return [*base, "-m", *module] if module else base


def cmd_versions(a: argparse.Namespace) -> int:
    """Notes the versions and says what changed in the last day: `UPDATED <tool>` lines for the self-test's summary, then whether
    the wake drill runs after an update of Claude Code (it starts two real sessions, so only with HUB_WAKE_ON_UPDATE=on)."""
    lay = layout()
    run = str(lay.data / "run")
    versions.note(
        run, versions.current(str(lay.home), os.environ.get("VERSIONS_BREW") or versions.BREW)
    )
    got = versions.changed(run, 26 * 3600)  # a night after the last, with some room
    for tool in sorted({c["tool"] for c in got}):
        print(f"UPDATED {tool}")
    for c in got:
        print(f"versions: {versions.words(c)}", file=sys.stderr)
    if any(c["tool"] == "claude" for c in got):
        try:
            on = load_prod_env(lay.prod_env).get("HUB_WAKE_ON_UPDATE") == "on"
        except ConfigError:
            on = False
        print("WAKE-DRILL on" if on else "WAKE-DRILL practice")
    return 0


def cmd_render(a: argparse.Namespace) -> int:
    lay = layout()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    path_env = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    for unit in a.units or ALL_UNITS:
        try:
            data = render(unit, repo=REPO, uv=a.uv or _uv(), lay=lay, path_env=path_env)
        except RenderError as e:
            print(f"{unit}: {e}", file=sys.stderr)
            return 1
        target = out / f"com.agent-infra.{unit}.plist"
        target.write_bytes(data)
        os.chmod(target, 0o644)
        print(target)
    return 0


def cmd_check(a: argparse.Namespace) -> int:
    lay = layout()
    try:
        site = load_prod_env(lay.prod_env)
    except ConfigError as e:
        print(f"{a.service}: {e}", file=sys.stderr)
        return EX_CONFIG
    problems = check_service(a.service, lay, site)
    for p in problems:
        print(f"{a.service}: {p}", file=sys.stderr)
    if not problems:
        print(f"{a.service}: secrets and config ok")
    return EX_CONFIG if problems else 0


def _fail_config(a: argparse.Namespace) -> int:
    """Config failure: wait before exiting so launchd's KeepAlive does not turn it into a hot loop
    that fills the error log (AGENT_INFRA_FAIL_SLEEP seconds, default 60; tests use 0)."""
    if not a.dry_run:
        time.sleep(float(os.environ.get("AGENT_INFRA_FAIL_SLEEP", "60")))
    return EX_CONFIG


def cmd_run(a: argparse.Namespace) -> int:
    lay = layout()

    def log(word: str) -> None:
        print(f"{a.service}: {word}", file=sys.stderr, flush=True)

    try:
        loaded = load_site(lay.prod_env, log)
    except ConfigError as e:
        print(f"{a.service}: refusing to start: {e}", file=sys.stderr)
        return _fail_config(a)

    def restore(site: dict[str, str]) -> None:
        from ops import dbrestore  # only the start of the hub needs it

        if word := dbrestore.before_start(lay.hub_db, lay.backups, lay.data / "run", lay.data, site.get("HUB_AUTO_RESTORE")):  # fmt: skip
            print(word, file=sys.stderr, flush=True)

    # a database that is gone is the restore's case too, and the start check below refuses it
    if a.service == "hub" and not a.dry_run and not lay.hub_db.exists():
        restore(loaded.env)
    problems = check_service(a.service, lay, loaded.env)
    # a line that loads but that the start check refuses: the good copy helps there too, if it passes that check
    if problems and not loaded.wrong and (kept := good_copy(lay.prod_env)):
        if not check_service(a.service, lay, kept.env) and use_good(kept, problems[0], log):
            loaded, problems = Site(kept.env, None, problems[0]), []
    if problems:
        for p in problems:
            print(f"{a.service}: refusing to start: {p}", file=sys.stderr)
        return _fail_config(a)
    site = loaded.env
    if not a.dry_run:  # heartbeat.sh tells him once; a prod.env that loads again takes it back
        _tell_settings(lay, told(loaded.wrong) if loaded.wrong else "")
    env = service_env(a.service, lay, site)
    cmd = argv(a.service, sys.executable)
    if a.dry_run:
        print(" ".join(cmd))
        print(f"cwd={lay.data}")
        for k in sorted(env):
            print(f"{k}={'<set>' if 'PASSWORD' in k or 'TOKEN' in k else env[k]}")
        return 0
    if a.service == "hub":
        if word := dbguard.before_start(lay.hub_db, lay.backups, lay.data / "run"):
            print(word, file=sys.stderr, flush=True)
        restore(site)
    os.chdir(lay.data)  # NOT the repo: pydantic's env_file=".env" would otherwise load a dev .env
    # through ops/supervise.py: the service runs in its own process group and nothing of it survives a stop
    takeover = site.get(
        "HUB_TAKEOVER", "practice"
    )  # what a start does with an older copy still running: on | practice | off
    flags = ["--name", a.service, "--run-dir", str(lay.data / "run"), "--takeover", takeover if takeover in ("on", "off") else "practice"]  # fmt: skip
    if site and loaded.text is not None:
        flags += _to_keep(lay, a.service, loaded.text)
    sup = [
        sys.executable,
        "-I",
        "-S",
        str(REPO / "ops" / "supervise.py"),
        "--guard",
        *flags,
        "--",
        *cmd,
    ]
    os.execve(sup[0], sup, env)  # noqa: S606 (fixed argv, minimal env)
    return 0  # unreachable


def _tell_settings(lay: Layout, sentence: str) -> None:
    try:
        dbguard.say(lay.data / "run", "settings", sentence)
    except OSError:
        pass  # a start never waits on a sentence


def _to_keep(lay: Layout, service: str, text: str) -> list[str]:
    """The settings this start read, set aside: ops/supervise.py makes them the good copy once the service has stayed up."""
    aside = lay.data / "run" / f"prod.env.{service}.try"
    try:
        aside.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private(aside, text)
    except OSError:
        return []  # a start never waits on its own safety net
    return ["--good", str(aside)]


def cmd_set(a: argparse.Namespace) -> int:
    try:
        set_setting(layout().prod_env, a.key, a.value)
    except (ConfigError, OSError) as e:
        print(f"set: nothing changed: {e}", file=sys.stderr)
        return 1
    _tell_settings(layout(), "")  # the file loads again
    print(f"set {a.key} in prod.env (a service reads it at its next start)")
    return 0


def _indexer_running() -> bool:
    """True if something answers on the indexer's loopback healthz port."""
    import socket

    with socket.socket() as sk:
        sk.settimeout(0.5)
        return sk.connect_ex(("127.0.0.1", 8711)) == 0


def cmd_brain(a: argparse.Namespace) -> int:
    """`python -m brain ARGS` with the production environment, built exactly like `ops run brain-indexer`
    (same checks, same minimal env, data dir as cwd) minus the healthz port, so it can never clash with
    the running indexer's. `rebuild` rewrites the graph and the indexer's state db, `wipe` empties the graph: both refused while the
    indexer is running. `rebuild --diff` only reads and runs beside it."""
    args = [x for x in a.args if x != "--"] if a.args[:1] == ["--"] else list(a.args)
    lay = layout()
    try:
        site = load_site(
            lay.prod_env, lambda word: print(f"brain: {word}", file=sys.stderr, flush=True)
        ).env
    except ConfigError as e:
        print(f"brain: refusing to run: {e}", file=sys.stderr)
        return EX_CONFIG
    problems = check_service("brain-indexer", lay, site)
    if problems:
        for p in problems:
            print(f"brain: refusing to run: {p}", file=sys.stderr)
        return EX_CONFIG
    writes = args[:1] == ["wipe"] or (args[:1] == ["rebuild"] and "--diff" not in args)
    if writes and not a.dry_run and _indexer_running():
        print(
            f"brain: the indexer is running (127.0.0.1:8711); a {args[0]} rewrites its graph"
            + (" and state" if args[0] == "rebuild" else " (it would NOT refill it)")
            + ".\n"
            '  stop it:  scripts/prod.sh stop brain-indexer --why "a rebuild"\n'
            "  then rerun this, then start it: scripts/prod.sh start brain-indexer",
            file=sys.stderr,
        )
        return 1
    env = service_env("brain-indexer", lay, site)
    env.pop("BRAIN_HEALTHZ_HOST", None)
    env.pop("BRAIN_HEALTHZ_PORT", None)
    cmd = [*_cli("brain"), *args]
    if a.dry_run:
        print(" ".join(cmd))
        print(f"cwd={lay.data}")
        return 0
    os.chdir(lay.data)  # NOT the repo: no dev .env
    os.execve(cmd[0], cmd, env)  # noqa: S606 (fixed argv prefix, minimal env)
    return 0  # unreachable


def cmd_hub(a: argparse.Namespace) -> int:
    """`python -m hub ARGS` (the admin CLI) on the PRODUCTION database with the production SETTINGS: the same minimal env the
    hub service starts with (prod.env HUB_* keys + the fixed wiring), data dir as cwd (no dev .env). Without this the CLI ran with
    default settings, so anything configured in prod.env (HUB_BRAIN_DEEN_AGENTS, HUB_OPEN_CONTACT_KINDS, the brain-mcp URL
    for the cache clear) silently did not apply to `hub agent sync-brain-scopes` (TASK-127)."""
    args = [x for x in a.args if x != "--"] if a.args[:1] == ["--"] else list(a.args)
    lay = layout()
    try:
        site = load_prod_env(lay.prod_env)
    except ConfigError as e:
        print(f"hub: refusing to run: {e}", file=sys.stderr)
        return EX_CONFIG
    if not lay.hub_db.is_file():
        print("hub: no production database yet: run init-hub first", file=sys.stderr)
        return EX_CONFIG
    if (lay.data / ".env").exists():
        print(
            f"hub: {lay.data / '.env'} exists: it would be loaded as settings; remove it",
            file=sys.stderr,
        )
        return EX_CONFIG
    env = service_env("hub", lay, site)
    cmd = [
        *_cli(),
        "-m",
        "hub",
        *args,
    ]  # the services' `uv run ... python` prefix
    if a.dry_run:
        print(" ".join(cmd))
        print(f"cwd={lay.data}")
        return 0
    os.chdir(lay.data)
    os.execve(cmd[0], cmd, env)  # noqa: S606 (fixed argv prefix, minimal env)
    return 0  # unreachable


def cmd_backup(a: argparse.Namespace) -> int:
    lay = layout()
    try:
        dest = bk.backup_sqlite(lay.hub_db, lay.backups)
    except (bk.BackupError, OSError, sqlite3.Error) as e:
        # this job is the only one that rotates: also on a night without a backup
        rotate_logs(lay.logs)
        print(f"backup failed: {e}", file=sys.stderr)
        with contextlib.suppress(OSError):  # no room for a note either: the disk has its own alarm
            bk.failed(lay.data / "run", e)
        return 1
    bk.worked(lay.data / "run")
    if a.hourly:
        with contextlib.suppress(OSError):  # unmarked it is kept as a deploy's is
            bk.mark_hourly(dest)
    gone = bk.rotate(lay.backups, a.keep)
    rotated = rotate_logs(lay.logs)
    print(f"backup {dest.name} ok; rotated out {len(gone)} old backup(s), {len(rotated)} log(s)")
    if a.files:  # the scheduled job only: a deploy must not stop for it; taken once a day
        try:
            print(files_copy.take(lay))
        except OSError as e:
            print(f"files: not copied: {type(e).__name__}", file=sys.stderr)
            return 1  # the database's backup is good; the job's own note (ops/job.py) shows this
    return 0


def cmd_no_uv(a: argparse.Namespace) -> int:
    """A deploy rewrites an installed plist of hub-node or team-supervisor to start without uv, only when the release's own Python
    can import the service. Says one line; a plist that needs nothing is not mentioned."""
    plist = Path(a.plist)
    new = without_uv(plist.read_bytes())
    if new is None:
        return 0
    data, python, module = new
    folder = python.parents[2]
    try:
        ok = subprocess.run([str(python), "-c", f"import {module}.__main__"], cwd=folder, capture_output=True, timeout=60, check=False).returncode == 0  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        ok = False
    if not ok:
        print(f"{plist.stem}: still starts through uv: {python} cannot import {module}")
        return 1
    fresh = plist.with_name(plist.name + ".new")
    fresh.write_bytes(data)
    fresh.chmod(0o644)
    os.replace(fresh, plist)  # whole, or as it was
    print(f"{plist.stem}: starts without uv from now on")
    return 0


def cmd_migrations(a: argparse.Namespace) -> int:
    for name, why in schema_step.between(Path(a.repo), a.old, a.new):
        if why or not a.breaking:
            print(f"{name}: the older code {f'may not run on it ({why})' if why else 'can run on it'}")  # fmt: skip
    return 0


def cmd_measure(a: argparse.Namespace) -> int:
    lay = layout()
    file = measure.path(lay)
    if a.show:
        rows = measure.read(file)[-a.show :]
        print("\n".join(measure.say(r) for r in rows) or "no day measured yet")
        return 0
    if not lay.hub_db.is_file():
        print("measure: no hub database", file=sys.stderr)
        return 1
    try:
        public = load_prod_env(lay.prod_env).get("HUB_PUBLIC_BASE_URL", "")
    except (ConfigError, OSError):
        public = ""
    hub = os.environ.get("MEASURE_HUB") or measure.HUB  # a drill's copy has its own port
    line = measure.take(
        lay, datetime.now(UTC), os.environ.get("HUB_TOKEN_SELFTEST", ""), public, hub=hub
    )
    measure.keep(file, line)
    print(measure.say(line))
    return 0


def cmd_restore_check(a: argparse.Namespace) -> int:
    try:
        counts = bk.restore_check(Path(a.file))
    except bk.BackupError as e:
        print(f"restore-check failed: {e}", file=sys.stderr)
        return 1
    print("integrity ok; rows: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    return 0


def cmd_health(a: argparse.Namespace) -> int:
    res = hl.check_all()
    for h in res:
        print(f"{'ok  ' if h.ok else 'DOWN'} {h.name:<14} {h.detail}")
    state, detail = settings_row(layout().prod_env)
    print(f"{ {'ok': 'ok  ', 'warn': 'WARN', 'down': 'DOWN'}[state] } {'settings':<14} {detail}")
    # the services around the hub (TASK-079): read-only; "off" (not installed) and WARN do not fail the status, DOWN does
    rows = sv.gather(layout(), uid=os.getuid())
    for r in rows:
        print(
            f"{ {'ok': 'ok  ', 'warn': 'WARN', 'down': 'DOWN', 'off': 'off '}[r.state] } {r.name:<14} {r.detail}"
        )
    up = all(h.ok for h in res) and not any(r.state == sv.DOWN for r in rows)
    return 0 if up and state != "down" else 1


def cmd_ports(a: argparse.Namespace) -> int:
    """`ops ports <service>`: the loopback ports to free before a restart, space separated (prod.sh restart)."""
    try:
        site = load_site(layout().prod_env, lambda _word: None).env
    except ConfigError:
        site = {}
    print(" ".join(str(p) for p in hl.service_ports(a.service, site)))
    return 0


def cmd_url(a: argparse.Namespace) -> int:
    print(hl.service_url(a.service))
    return 0


def cmd_ram(a: argparse.Namespace) -> int:
    procs = hl.processes()
    for k, v in hl.rss_mb(procs).items():
        budget = hl.RAM_BUDGET_MB[k]
        print(f"{'ok  ' if v <= budget else 'OVER'} {k:<10} {v:7.0f} MB (budget {budget} MB)")
    left = hl.orphans(procs)
    if left:
        pids = " ".join(str(p.pid) for p in left)
        mb = sum(p.mb for p in left)
        print(
            f"WARN orphans    {mb:7.0f} MB left over from an old run, not counted above: pids {pids}"
        )
    return 0


def _keep(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError(
            "--keep must be at least 1 (the newest backup is never deleted)"
        )
    return n


def main(args: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ops")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("render")
    r.add_argument("--out", required=True)
    r.add_argument("--uv")
    r.add_argument("units", nargs="*", choices=[*ALL_UNITS, []])
    r.set_defaults(fn=cmd_render)
    c = sub.add_parser("check")
    c.add_argument("service", choices=[*SERVICES, "backup"])
    c.set_defaults(fn=cmd_check)
    x = sub.add_parser("run")
    x.add_argument("service", choices=SERVICES)
    x.add_argument("--dry-run", action="store_true")
    x.set_defaults(fn=cmd_run)
    br = sub.add_parser("brain")
    br.add_argument("--dry-run", action="store_true")
    br.add_argument("args", nargs=argparse.REMAINDER)
    br.set_defaults(fn=cmd_brain)
    hb = sub.add_parser("hub")
    hb.add_argument("--dry-run", action="store_true")
    hb.add_argument("args", nargs=argparse.REMAINDER)
    hb.set_defaults(fn=cmd_hub)
    b = sub.add_parser("backup")
    b.add_argument(
        "--keep",
        type=_keep,
        help="keep only the newest N (without it: the newest few and one per day)",
    )
    b.add_argument("--files", action="store_true", help="also today's copy of files and settings")
    b.add_argument(
        "--hourly", action="store_true", help="the scheduled job's copy: rotated by itself"
    )
    b.set_defaults(fn=cmd_backup)
    mi = sub.add_parser("migrations")
    mi.add_argument("old")
    mi.add_argument("new")
    mi.add_argument("--repo", default=".")
    mi.add_argument("--breaking", action="store_true", help="only those older code may not run on")
    mi.set_defaults(fn=cmd_migrations)
    rc = sub.add_parser("restore-check")
    rc.add_argument("file")
    rc.set_defaults(fn=cmd_restore_check)
    m = sub.add_parser("measure")
    m.add_argument("--show", type=int, metavar="DAYS", help="print the last days, measure nothing")
    m.set_defaults(fn=cmd_measure)
    st = sub.add_parser("set")  # one setting, written only if prod.env still loads
    st.add_argument("key")
    st.add_argument("value")
    st.set_defaults(fn=cmd_set)
    nu = sub.add_parser(
        "no-uv"
    )  # hub-node and team-supervisor: start from the release's own Python
    nu.add_argument("plist")
    nu.set_defaults(fn=cmd_no_uv)
    sub.add_parser("versions").set_defaults(fn=cmd_versions)
    sub.add_parser("health").set_defaults(fn=cmd_health)
    sub.add_parser("ram").set_defaults(fn=cmd_ram)
    for name, fn in (("ports", cmd_ports), ("url", cmd_url)):
        q = sub.add_parser(name)
        q.add_argument("service", choices=SERVICES)
        q.set_defaults(fn=fn)
    ns = p.parse_args(args)
    return int(ns.fn(ns))


if __name__ == "__main__":
    raise SystemExit(main())
