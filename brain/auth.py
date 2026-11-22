"""Google OAuth for the indexer: `brain auth` (loopback + PKCE) and where the refresh token lives.

Scope is `drive.readonly` and nothing broader. The refresh token is stored in the macOS Keychain
(via `security`, secret passed on stdin so it never appears in a process listing) with a 0600 file
fallback, or only in a file when BRAIN_TOKEN_FILE points at a Docker secret. It is never written
into the repository, logged, or passed through to anyone else.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from brain.drive import SCOPES

_NOT_FOUND = 44  # `security` exit status: item not found
log = logging.getLogger("brain.auth")
DOCKER_SECRETS = "/run/secrets/"  # mounted 0444 by Docker: the mode check does not apply there


class AuthError(Exception):
    pass


def read_secret_file(path: str | Path) -> str:
    """Contents of a token file, refusing one that is readable by group/other (like FileStore).
    Docker secrets (/run/secrets/*) are exempt: Docker mounts them world-readable inside the
    container's own namespace."""
    p = Path(path).expanduser()
    try:
        st = p.stat()
    except FileNotFoundError as e:
        raise AuthError(f"{p} not found") from e
    if not str(p).startswith(DOCKER_SECRETS) and st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise AuthError(f"{p} is readable by others (mode {stat.S_IMODE(st.st_mode):o}); chmod 600")
    return p.read_text().strip()


class TokenStore(Protocol):
    def load(self) -> dict[str, Any] | None: ...

    def save(self, info: dict[str, Any]) -> None: ...

    def delete(self) -> None: ...


# --------------------------------------------------------------------------------------------
# stores
# --------------------------------------------------------------------------------------------
class FileStore:
    """A JSON file readable only by its owner (0600, directory 0700)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()

    def load(self) -> dict[str, Any] | None:
        try:
            st = self.path.stat()
        except FileNotFoundError:
            return None
        if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise AuthError(
                f"{self.path} is readable by others (mode {stat.S_IMODE(st.st_mode):o}); "
                "run `chmod 600` on it or re-run `brain auth`"
            )
        try:
            data = json.loads(self.path.read_text())
        except ValueError as e:
            raise AuthError(f"{self.path} is not valid JSON") from e
        return data if isinstance(data, dict) else None

    def save(self, info: dict[str, Any]) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # born 0600
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(info, f)
            os.replace(tmp, self.path)
        except BaseException:
            tmp.unlink(missing_ok=True)  # never leave a half-written secret behind
            raise

    def delete(self) -> None:
        self.path.unlink(missing_ok=True)


Runner = Callable[..., Any]


class KeychainStore:
    """macOS Keychain generic password. Tests inject `runner`; they never touch a real keychain."""

    def __init__(self, service: str, account: str, runner: Runner = subprocess.run) -> None:
        for v in (service, account):  # they go into a `security -i` command line
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", v):
                raise AuthError(f"keychain service/account must match [A-Za-z0-9._-]: {v!r}")
        self.service, self.account, self.run = service, account, runner

    @staticmethod
    def available() -> bool:
        return sys.platform == "darwin" and shutil.which("security") is not None

    def load(self) -> dict[str, Any] | None:
        res = self.run(
            ["security", "find-generic-password", "-a", self.account, "-s", self.service, "-w"],
            capture_output=True,
            text=True,
        )
        if res.returncode == _NOT_FOUND:
            return None
        if res.returncode != 0:
            raise AuthError(f"keychain read failed (exit {res.returncode})")
        try:
            data = json.loads(base64.b64decode(res.stdout.strip(), validate=True))
        except (ValueError, binascii.Error) as e:
            raise AuthError("keychain item is not a brain token") from e
        return data if isinstance(data, dict) else None

    def save(self, info: dict[str, Any]) -> None:
        secret = base64.b64encode(json.dumps(info).encode()).decode()  # shell-safe, no quotes
        # `security -i` reads its command from stdin: the secret never appears in argv / `ps`.
        cmd = f"add-generic-password -a {self.account} -s {self.service} -w {secret} -U\n"
        res = self.run(["security", "-i"], input=cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise AuthError(f"keychain write failed (exit {res.returncode})")

    def delete(self) -> None:
        self.run(
            ["security", "delete-generic-password", "-a", self.account, "-s", self.service],
            capture_output=True,
            text=True,
        )


class ChainStore:
    """Primary store with a fallback: load tries each in order; save uses the first that works."""

    def __init__(self, *stores: TokenStore) -> None:
        self.stores = stores

    def load(self) -> dict[str, Any] | None:
        for s in self.stores:
            try:
                got = s.load()
            except AuthError as e:  # e.g. keychain access denied: say so, then try the next store
                log.warning("token store %s unusable: %s", type(s).__name__, e)
                continue
            if got is not None:
                return got
        return None

    def save(self, info: dict[str, Any]) -> None:
        errors: list[str] = []
        for s in self.stores:
            try:
                s.save(info)
                return
            except (AuthError, OSError) as e:
                errors.append(str(e))
        raise AuthError("could not store the token: " + "; ".join(errors))

    def delete(self) -> None:
        for s in self.stores:
            s.delete()


def default_store(
    token_file: str,
    keychain_service: str,
    keychain_account: str,
    *,
    explicit_file: bool = False,
    runner: Runner = subprocess.run,
) -> TokenStore:
    """A Docker secret / explicit file path -> that file only. On macOS: Keychain, file fallback."""
    file_store = FileStore(token_file)
    if explicit_file or not KeychainStore.available():
        return file_store
    return ChainStore(KeychainStore(keychain_service, keychain_account, runner), file_store)


# --------------------------------------------------------------------------------------------
# credentials and the interactive flow
# --------------------------------------------------------------------------------------------
def authorized_user_info(client_config: dict[str, Any], refresh_token: str) -> dict[str, Any]:
    c = client_config.get("installed") or client_config.get("web") or {}
    return {
        "type": "authorized_user",
        "client_id": c.get("client_id"),
        "client_secret": c.get("client_secret"),
        "token_uri": c.get("token_uri", "https://oauth2.googleapis.com/token"),
        "refresh_token": refresh_token,
        "scopes": list(SCOPES),
    }


def load_credentials(store: TokenStore) -> Any:
    """google Credentials from the stored info. Refuses anything not exactly drive.readonly."""
    from google.oauth2.credentials import Credentials

    info = store.load()
    if not info or not info.get("refresh_token"):
        raise AuthError("no saved Google credentials: run `brain auth`")
    if set(info.get("scopes") or []) != set(SCOPES):
        raise AuthError("saved credentials do not have exactly the drive.readonly scope")
    return Credentials.from_authorized_user_info(info, scopes=SCOPES)


FlowFactory = Callable[[str], Any]


def _installed_app_flow(client_json: str) -> Any:
    from google_auth_oauthlib.flow import InstalledAppFlow

    # autogenerate_code_verifier=True: PKCE (S256) on the loopback redirect.
    return InstalledAppFlow.from_client_secrets_file(
        client_json, scopes=SCOPES, autogenerate_code_verifier=True
    )


def run_auth_flow(
    client_json: str,
    store: TokenStore,
    *,
    flow_factory: FlowFactory = _installed_app_flow,
    open_browser: bool = True,
) -> None:
    """Interactive consent in the browser (needs a human), then store the refresh token."""
    path = Path(client_json).expanduser()
    if not path.is_file():
        raise AuthError(
            f"OAuth client JSON not found at {path}. Create a Desktop-app client in Google "
            "Cloud Console and save it there (see NEEDS-USER NU-3)."
        )
    try:
        config = json.loads(path.read_text())
    except ValueError as e:
        raise AuthError(f"{path} is not valid JSON") from e
    flow = flow_factory(str(path))
    creds = flow.run_local_server(
        host="127.0.0.1",
        bind_addr="127.0.0.1",
        port=0,
        open_browser=open_browser,
        access_type="offline",
        prompt="consent",  # force a refresh token even if the app was authorised before
        authorization_prompt_message="Open this URL to authorize read-only Drive access:\n{url}",
        success_message="brain auth done: you can close this window.",
    )
    if not getattr(creds, "refresh_token", None):
        raise AuthError(
            "Google returned no refresh token. Remove this app at "
            "myaccount.google.com/permissions and run `brain auth` again."
        )
    granted = set(getattr(creds, "scopes", None) or SCOPES)
    if granted - set(SCOPES):
        raise AuthError(f"Google granted extra scopes {sorted(granted - set(SCOPES))}: refusing")
    store.save(authorized_user_info(config, creds.refresh_token))


def check_credentials(creds: Any) -> None:
    """Force a token refresh now (network): raises AuthError if Google refuses the credentials."""
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request

    try:
        creds.refresh(Request())
    except RefreshError as e:
        raise AuthError(
            f"Google refused the saved credentials ({str(e)[:120]}): run `brain auth`"
        ) from e


# --------------------------------------------------------------------------------------------
# service account (preferred: no refresh token that expires, no OAuth consent screen)
# --------------------------------------------------------------------------------------------
SA_TOKEN_HOSTS = ("oauth2.googleapis.com", "accounts.google.com")
SA_FIELDS = ("client_email", "private_key", "token_uri")
MAX_KEY_BYTES = 16 * 1024


def read_private_file(path: Path) -> str | None:
    """Text of a regular file we own with no group/other access, opened O_NOFOLLOW. None when the
    file is absent or empty (an empty placeholder counts as "not set"). Docker secrets
    (/run/secrets/*) are exempt from the owner/mode checks: Docker mounts them 0444 as root."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError as e:  # a symlink (ELOOP) or an unreadable path
        raise AuthError(f"{path} cannot be opened safely (not a plain file?)") from e
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise AuthError(f"{path} is not a regular file")
        if not str(path).startswith(DOCKER_SECRETS):
            if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise AuthError(
                    f"{path} is readable by others (mode {stat.S_IMODE(st.st_mode):o}); chmod 600"
                )
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise AuthError(f"{path} is not owned by the current user")
        if st.st_size == 0:
            return None
        if st.st_size > MAX_KEY_BYTES:
            raise AuthError(f"{path} is too large to be a service account key")
        with os.fdopen(fd, "r", closefd=False) as f:
            return f.read()
    finally:
        os.close(fd)


def load_service_account(path: str | Path) -> tuple[Any, str] | None:
    """(Credentials, service account email) from a key file, or None if the file is absent/empty.

    Scope is exactly drive.readonly. The key is parsed locally (no network); a malformed or
    surprising file is an error, never a silent fallback to something else."""
    text = read_private_file(Path(path).expanduser())
    if text is None:
        return None
    try:
        info = json.loads(text)
    except ValueError as e:
        raise AuthError("service account key is not valid JSON") from e
    if not isinstance(info, dict) or info.get("type") != "service_account":
        raise AuthError("service account key must be a JSON key file with type=service_account")
    if any(not isinstance(info.get(k), str) or not info[k] for k in SA_FIELDS):
        raise AuthError("service account key is missing client_email, private_key or token_uri")
    host = re.sub(r"^https://([^/]+)/.*$", r"\1", info["token_uri"])
    if not info["token_uri"].startswith("https://") or host not in SA_TOKEN_HOSTS:
        raise AuthError("service account key has an unexpected token_uri")
    from google.oauth2 import service_account

    try:
        creds = service_account.Credentials.from_service_account_info(info, scopes=list(SCOPES))
    except (ValueError, KeyError) as e:
        raise AuthError("service account key could not be parsed (bad private_key?)") from e
    if set(creds.scopes or []) != set(SCOPES):
        raise AuthError("service account credentials do not have exactly the drive.readonly scope")
    return creds, info["client_email"]


class Resolved:
    """Which Google credentials are in use. kind: "service_account" | "oauth_user"."""

    def __init__(self, creds: Any, kind: str, identity: str = "") -> None:
        self.creds, self.kind, self.identity = creds, kind, identity

    def describe(self) -> str:
        if self.kind == "service_account":
            return (
                f"service account {self.identity} (drive.readonly; sees only items shared with it)"
            )
        return "OAuth user (drive.readonly)"


def resolve_credentials(sa_key_file: str, store: TokenStore) -> Resolved:
    """The service account wins when its key file exists (and is non-empty); otherwise the OAuth
    refresh token from `brain auth`."""
    sa = load_service_account(sa_key_file)
    if sa is not None:
        return Resolved(sa[0], "service_account", sa[1])
    return Resolved(load_credentials(store), "oauth_user")
