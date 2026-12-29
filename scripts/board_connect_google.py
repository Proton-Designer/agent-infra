#!/usr/bin/env python3
"""Sign in ONE Google account for ONE read-only scope, for the hub to read (docs/runbooks/collectors.md). Run it on the Mini:

    uv run python scripts/board_connect_google.py <gmail|calendar|drive> <personal|business>

Your browser opens; choose the account and allow the one permission shown. The token goes into the Keychain and nowhere else.
Board > Settings shows the exact command and sees by itself when it is there. Then nothing is left to do."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from brain.auth import KeychainStore, authorized_user_info
from hub.collectors.google import SCOPES
from hub.config import Settings
from hub.sources.registry import CATALOGUE, PERSONAL, keychain_item

CLIENT = "~/.config/agent-infra/google-oauth-client.json"


def item_name(kind: str, account: str, settings: Any) -> str:
    """The Keychain item the hub reads for this source."""
    if account == PERSONAL and kind == "gmail":
        return settings.collect_gmail_item
    if account == PERSONAL and kind == "calendar":
        return settings.collect_calendar_item
    return keychain_item(kind, account)


def sign_in(client_file: Path, scope: str) -> str:
    """The loopback flow with PKCE, on 127.0.0.1. Returns the refresh token."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(
        str(client_file), scopes=[scope], autogenerate_code_verifier=True
    )
    creds = flow.run_local_server(
        host="127.0.0.1", bind_addr="127.0.0.1", port=0, access_type="offline", prompt="consent"
    )
    token = getattr(creds, "refresh_token", None)
    if not token:
        raise SystemExit("Google gave no refresh token: nothing saved")
    granted = getattr(creds, "granted_scopes", None)
    if granted is not None and set(granted) != {scope}:
        raise SystemExit("Google granted other permissions than the one asked for: nothing saved")
    return token


def run(
    argv: list[str],
    *,
    sign: Callable[[Path, str], str] = sign_in,
    store: Callable[[str], Any] = lambda item: KeychainStore(item, "agent-hub"),
    client_file: Path | None = None,
    settings: Any = None,
) -> str:
    known = sorted({(e.kind, e.account) for e in CATALOGUE if e.kind in SCOPES})
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("kind", choices=sorted(SCOPES))
    parser.add_argument("account", choices=sorted({a for _, a in known}))
    args = parser.parse_args(argv)
    if (args.kind, args.account) not in known:
        parser.error(f"there is no {args.kind} source for the account {args.account}")
    path = client_file or Path(CLIENT).expanduser()
    if not path.exists():
        raise SystemExit(f"{path} is missing: the Desktop-app client file (NU-3)")
    scope = SCOPES[args.kind]
    refresh = sign(path, scope)
    info = authorized_user_info(json.loads(path.read_text()), refresh) | {"scopes": [scope]}
    item = item_name(args.kind, args.account, settings or Settings())
    store(item).save(info)
    return item


if __name__ == "__main__":
    print(f"saved as the Keychain item {run(sys.argv[1:])}")
