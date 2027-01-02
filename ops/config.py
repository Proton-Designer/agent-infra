"""prod.env (non-secret site settings), secret-file checks and the per-service environment."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from ops.paths import Layout

KEY = re.compile(r"^(HUB|BRAIN|NEO4J)_[A-Z0-9_]+$")
SECRETISH = re.compile(r"(TOKEN|PASSWORD|PASSWD|PASS|SECRET|KEY|AUTH|CRED)")
EX_CONFIG = 78
REPO = Path(__file__).resolve().parent.parent
NOT_SECRETS = frozenset(
    {"HUB_WAKE_SECRET_ITEMS", "HUB_OAUTH_AUTO_APPROVE"}
)  # Keychain item NAMES / public client-metadata URLs, not secrets ("OAUTH" contains "AUTH")
# an on/off value is a feature flag, never a secret, whatever the name says (HUB_CHAT_KEYS=1 tripped "KEY" on 2026-11-28)
FLAG_VALUES = frozenset({"0", "1", "true", "false", "on", "off", "yes", "no"})
# keys with these endings hold flags/paths/addresses, never a secret value (HUB_PUBLIC_OAUTH_ENABLED...)
SAFE_SUFFIXES = ("_FILE", "_ENABLED", "_ITEMS", "_HOSTS", "_URL", "_ADDRESS", "_TIMEZONE", "_PORT")


class ConfigError(Exception):
    pass


def load_prod_env(path: Path) -> dict[str, str]:
    """KEY=VALUE lines. Only HUB_/BRAIN_/NEO4J_ keys; a key that looks like a secret must be a
    *_FILE path (the secret itself lives in a 0600 file or the Keychain, never here)."""
    return parse_prod_env(read_prod_env(path))


def read_prod_env(path: Path) -> str:
    """The file's text, "" when there is none; ConfigError when it is not ours alone to read."""
    if not path.exists():
        return ""
    problem = secure_file(path)
    if problem:
        raise ConfigError(f"prod.env: {problem}")
    text = read_private(path)
    if text is None:
        raise ConfigError("prod.env: cannot be read safely")
    return text


def parse_prod_env(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        k, sep, v = line.partition("=")
        k, v = k.strip(), v.strip().strip("'\"")
        if not sep or not KEY.match(k):
            raise ConfigError(f"prod.env line {n}: expected HUB_*/BRAIN_*/NEO4J_* KEY=VALUE")
        if (
            SECRETISH.search(k)
            and not k.endswith(SAFE_SUFFIXES)
            and k not in NOT_SECRETS
            and v.lower() not in FLAG_VALUES
        ):
            raise ConfigError(f"prod.env line {n}: {k} looks like a secret; use a *_FILE path")
        out[k] = v
    return out


GOOD_ENV = "prod.env.good"  # in <data>/run: the settings of the last start that stayed up
FALLBACK_KEY = "HUB_SETTINGS_FALLBACK"  # read from that good copy: `on` uses it, anything else only says it would


class Site(NamedTuple):
    env: dict[str, str]
    text: str | None  # exactly what was loaded from prod.env; None when these are the good copy's
    wrong: str = ""  # why the good copy's are used


class Good(NamedTuple):
    env: dict[str, str]
    when: str


def good_copy(prod_env: Path) -> Good | None:
    good = prod_env.parent / "run" / GOOD_ENV
    try:
        if not good.is_file():
            return None
        when = datetime.fromtimestamp(good.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        return Good(load_prod_env(good), when)
    except (ConfigError, OSError):
        return None


def use_good(kept: Good, wrong: str, say: Callable[[str], None]) -> bool:
    """The good copy says whether it is used; `say` gets what is wrong either way (never a value)."""
    if kept.env.get(FALLBACK_KEY) != "on":
        say(f"would start on the good copy of {kept.when} ({FALLBACK_KEY} is not on): {wrong}")
        return False
    say(f"{wrong}; running on the good copy of {kept.when}, fix prod.env")
    return True


def load_site(prod_env: Path, say: Callable[[str], None]) -> Site:
    """The settings of a start. A prod.env that does not load stops it, unless a good copy is there and says to use it."""
    try:
        text = read_prod_env(prod_env)  # read once: what is checked is what is kept
        return Site(parse_prod_env(text), text)
    except ConfigError as e:
        kept = good_copy(prod_env)
        if kept is None or not use_good(kept, str(e), say):
            raise
        return Site(kept.env, None, str(e))


def settings_row(prod_env: Path) -> tuple[str, str]:
    """ops health: does prod.env load, and if not, what do the services do at their next start?"""
    try:
        load_prod_env(prod_env)
        return "ok", "prod.env loads"
    except ConfigError as e:
        try:
            load_site(prod_env, lambda _word: None)
        except ConfigError:
            return "down", f"{e}; the services will not start again until it is fixed"
        return "warn", f"{e}; the services start on the good copy"


def told(wrong: str) -> str:
    """The sentence for Ayman while a service runs on the good copy."""
    line = re.search(r"line (\d+)", wrong)
    what = (
        f"line {line.group(1)} of prod.env is wrong" if line else "prod.env cannot be used as it is"
    )
    return f"The hub runs on its last good settings: {what}."


def set_setting(prod_env: Path, key: str, value: str) -> None:
    """Write KEY=VALUE (the last line of that key, or a new one) only if the whole file then loads; else ConfigError, unchanged."""
    if not KEY.match(key) or "\n" in value or "\r" in value:
        raise ConfigError("expected a HUB_*/BRAIN_*/NEO4J_* key and a value of one line")
    old = ""
    if prod_env.exists() or prod_env.is_symlink():
        got = None if secure_file(prod_env) else read_private(prod_env)
        if got is None:
            raise ConfigError("prod.env: not a private regular file of ours")
        old = got
    lines = old.splitlines()
    at = [i for i, x in enumerate(lines) if x.partition("=")[0].strip() == key]
    if at:
        lines[at[-1]] = f"{key}={value}"
    else:
        lines.append(f"{key}={value}")
    tmp = prod_env.with_name(f".{prod_env.name}.{os.getpid()}")
    try:
        write_private(tmp, "\n".join(lines) + "\n")
        load_prod_env(tmp)
        os.replace(tmp, prod_env)
    finally:
        tmp.unlink(missing_ok=True)


def write_private(p: Path, text: str) -> None:
    with open(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)


def read_private(p: Path) -> str | None:
    """Contents via O_NOFOLLOW + fstat (regular, ours, no group/other access); None if unsafe."""
    try:
        fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
            or st.st_uid != os.getuid()
        ):
            return None
        with os.fdopen(fd, "r", closefd=False) as f:
            return f.read(1_000_000)
    finally:
        os.close(fd)


def secure_file(p: Path) -> str | None:
    """None if `p` is a regular file (not a symlink) owned by us with no group/other access."""
    try:
        st = p.lstat()
    except FileNotFoundError:
        return "missing"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return "not a regular file"
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        return "permissions must be 0600"
    if st.st_uid != os.getuid():
        return "not owned by this user"
    if st.st_size == 0:
        return "empty"
    return None


def keychain_has(service: str, account: str) -> bool:
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-a", account],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def check_service(
    name: str,
    lay: Layout,
    site: dict[str, str],
    *,
    keychain: Callable[[str, str], bool] = keychain_has,
    google_token_file: Path | None = None,
    service_account_file: Path | None = None,
) -> list[str]:
    """Human-readable problems that must be fixed before `name` may start (empty = ok)."""
    problems: list[str] = []

    def need(p: Path, what: str, nu: str = "") -> None:
        why = secure_file(p)
        if why:
            problems.append(f"{what}: {p} ({why}){' - ' + nu if nu else ''}")

    if (lay.data / ".env").exists():
        problems.append(
            f"{lay.data / '.env'} exists: services would load it as settings; remove it"
        )
    if name == "hub":
        if not lay.hub_db.exists():
            problems.append(
                f"hub database missing: run `scripts/prod.sh init-hub` once ({lay.hub_db})"
            )
    elif name == "brain-mcp":
        need(
            lay.secrets / "brain_service_token",
            "brain service token (hub agent with auth:introspect)",
        )
        need(lay.secrets / "neo4j_password", "Neo4j password")
    elif name == "brain-indexer":
        need(lay.secrets / "neo4j_password", "Neo4j password")
        if not site.get("BRAIN_ROOT_FOLDER_ID"):
            problems.append("BRAIN_ROOT_FOLDER_ID is not set in prod.env (NU-3)")
        tok = google_token_file or Path("~/.config/agent-infra/brain-token.json").expanduser()
        sa = (
            service_account_file
            or Path(
                site.get("BRAIN_GOOGLE_SA_KEY_FILE")
                or "~/.config/agent-infra/google-service-account.json"
            ).expanduser()
        )
        # Drive credential: the service-account key (the Atlas folder is shared with it), or the OAuth
        # refresh token in the Keychain / a 0600 file (NU-7). Any one is enough.
        if not (
            secure_file(sa) is None
            or keychain("agent-infra-brain", "google-drive")
            or secure_file(tok) is None
        ):
            problems.append(
                "Google Drive credentials: put the service-account key at "
                "~/.config/agent-infra/google-service-account.json (0600) or run `scripts/brain-dev.sh auth` (NU-7)"
            )
    elif name == "backup":
        pass
    else:
        problems.append(f"unknown service {name!r}")
    return problems


def service_env(name: str, lay: Layout, site: dict[str, str]) -> dict[str, str]:
    """The environment a service starts with: a minimal base, prod.env, then the fixed wiring
    (which prod.env cannot override: hosts, ports and secret locations)."""
    base = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR", "USER") if k in os.environ}
    # the .venv's commands first, as `uv run` had it
    base["PATH"] = os.pathsep.join(
        x for x in (str(Path(sys.executable).parent), base.get("PATH")) if x
    )
    prefixes = (
        ("HUB_",) if name == "hub" else ("BRAIN_", "NEO4J_")
    )  # each service sees only its own settings
    mine = {k: v for k, v in site.items() if k.startswith(prefixes)}
    # the repo is on PYTHONPATH because services run with the DATA dir as cwd (no repo .env is ever loaded)
    env = {**base, **mine, "PYTHONPATH": str(REPO)}
    sec = lay.secrets
    if name == "hub":
        env |= {
            "HUB_HOST": "127.0.0.1",
            "HUB_PORT": "8700",
            "HUB_DB_PATH": str(lay.hub_db),
            "HUB_BRAIN_MCP_URL": "http://127.0.0.1:8710",
            "HUB_BRAIN_SERVICE_TOKEN_FILE": str(sec / "brain_service_token"),
        }
    elif name == "brain-mcp":
        env |= {
            "BRAIN_HOST": "127.0.0.1",
            "BRAIN_PORT": "8710",
            "BRAIN_HUB_URL": "http://127.0.0.1:8700",
            "BRAIN_SERVICE_TOKEN_FILE": str(sec / "brain_service_token"),
            "BRAIN_NEO4J_PASSWORD_FILE": str(sec / "neo4j_password"),
            "BRAIN_STATE_PATH": str(lay.indexer_db),  # opened read only: the findings listing
        }
    elif name == "brain-indexer":
        env |= {
            "BRAIN_HEALTHZ_HOST": "127.0.0.1",
            "BRAIN_HEALTHZ_PORT": "8711",
            "BRAIN_STATE_PATH": str(lay.indexer_db),
            "BRAIN_NEO4J_PASSWORD_FILE": str(sec / "neo4j_password"),
            # its sign of life (ops/beats.py) goes beside ITS data: without this a copy's indexer would write over the live one's
            "AGENT_INFRA_DATA": str(lay.data),
        }
        hub_token = sec / "brain_indexer_hub_token"  # the PATH only: nothing here reads it
        if hub_token.is_file():  # without it the indexer and the nightly can tell nobody anything
            env |= {
                "BRAIN_HUB_URL": "http://127.0.0.1:8700",
                "BRAIN_HUB_TOKEN_FILE": str(hub_token),
            }
    return env


def argv(name: str, python: str) -> list[str]:
    """The command line of each service. Hosts are literals: nothing can widen them. No `uv` above it (START-CHAIN I9): the
    .venv's own Python, so a broken or half upgraded uv stops a deploy and not a start."""
    base = [python, "-m"]
    if name == "hub":
        return [*base, "hub.serve", "--host", "127.0.0.1", "--port", "8700"]
    if name == "brain-mcp":
        return [
            *base,
            "uvicorn",
            "--factory",
            "brain.mcp.__main__:build",
            "--host",
            "127.0.0.1",
            "--port",
            "8710",
            # a client's open MCP stream otherwise keeps a stopping server alive for ever (BRAIN-MCP-ORPHANS)
            "--timeout-graceful-shutdown",
            "2",
        ]
    if name == "brain-indexer":
        return [*base, "brain", "run"]
    raise ConfigError(f"no command for {name!r}")
