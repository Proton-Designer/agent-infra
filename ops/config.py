"""prod.env (non-secret site settings), secret-file checks and the per-service environment."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path

from ops.paths import Layout

KEY = re.compile(r"^(HUB|BRAIN|NEO4J)_[A-Z0-9_]+$")
SECRETISH = re.compile(r"(TOKEN|PASSWORD|PASSWD|SECRET|API_?KEY|CREDENTIAL)")
EX_CONFIG = 78
NOT_SECRETS = frozenset({"HUB_WAKE_SECRET_ITEMS"})  # Keychain item NAMES, not secrets


class ConfigError(Exception):
    pass


def load_prod_env(path: Path) -> dict[str, str]:
    """KEY=VALUE lines. Only HUB_/BRAIN_/NEO4J_ keys; a key that looks like a secret must be a
    *_FILE path (the secret itself lives in a 0600 file or the Keychain, never here)."""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    problem = secure_file(path)
    if problem:
        raise ConfigError(f"prod.env: {problem}")
    for n, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        k, sep, v = line.partition("=")
        k, v = k.strip(), v.strip().strip("'\"")
        if not sep or not KEY.match(k):
            raise ConfigError(f"prod.env line {n}: expected HUB_*/BRAIN_*/NEO4J_* KEY=VALUE")
        if SECRETISH.search(k) and not k.endswith("_FILE") and k not in NOT_SECRETS:
            raise ConfigError(f"prod.env line {n}: {k} looks like a secret; use a *_FILE path")
        out[k] = v
    return out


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
                site.get("BRAIN_SERVICE_ACCOUNT_FILE")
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
    env = {**base, **site}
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
        }
    elif name == "brain-indexer":
        env |= {
            "BRAIN_HEALTHZ_HOST": "127.0.0.1",
            "BRAIN_HEALTHZ_PORT": "8711",
            "BRAIN_STATE_PATH": str(lay.indexer_db),
            "BRAIN_NEO4J_PASSWORD_FILE": str(sec / "neo4j_password"),
        }
    return env


def argv(name: str, uv: str) -> list[str]:
    """The command line of each service. Hosts are literals: nothing can widen them."""
    base = [uv, "run", "--frozen", "--no-dev"]
    if name == "hub":
        return [*base, "uvicorn", "hub.app:app", "--host", "127.0.0.1", "--port", "8700"]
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
        ]
    if name == "brain-indexer":
        return [*base, "python", "-m", "brain", "run"]
    raise ConfigError(f"no command for {name!r}")
