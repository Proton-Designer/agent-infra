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
