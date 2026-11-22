"""`python -m hub.bridges.gmail_auth` (run by Ayman, NU-10): one browser consent for the hub
mailbox with ONLY gmail.readonly + gmail.send, then the authorized-user JSON is written 0600 to
~/.config/agent-infra/gmail-token.json (or HUB_GMAIL_TOKEN_FILE). Needs an OAuth client JSON
(Desktop app) at HUB_GMAIL_CLIENT_FILE; neither file is ever committed."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from hub.bridges.gmail import SCOPES


def main() -> int:
    client = os.environ.get("HUB_GMAIL_CLIENT_FILE")
    if not client or not Path(client).expanduser().is_file():
        print("set HUB_GMAIL_CLIENT_FILE to the OAuth client (Desktop app) JSON", file=sys.stderr)
        return 2
    from google_auth_oauthlib.flow import InstalledAppFlow  # pyright: ignore

    creds = InstalledAppFlow.from_client_secrets_file(
        str(Path(client).expanduser()), list(SCOPES)
    ).run_local_server(port=0)
    out = Path(
        os.environ.get("HUB_GMAIL_TOKEN_FILE") or "~/.config/agent-infra/gmail-token.json"
    ).expanduser()
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(creds.to_json())
    print(f"wrote {out} (scopes: {', '.join(SCOPES)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
