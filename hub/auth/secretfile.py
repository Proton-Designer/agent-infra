"""Read a secret from a file the safe way (shared by every hub component that holds a token file).

O_NOFOLLOW + fstat on the OPENED descriptor, so there is no check-then-use gap: the file must be a
regular file, owned by this user, with no group/other access, and not empty. Docker secrets
(/run/secrets/*) are mounted 0444 root-owned inside the container: exempt from the owner/mode rule.
Never raises with the path or content in the message."""

from __future__ import annotations

import os
import stat
from pathlib import Path

DOCKER_SECRETS = "/run/secrets/"
MAX_BYTES = 16 * 1024


class SecretFileError(Exception):
    pass


def read_secret_file(path: str | Path) -> str:
    p = Path(path).expanduser()
    try:
        fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        raise SecretFileError("secret file not found") from None
    except OSError:
        raise SecretFileError(
            "secret file cannot be opened safely (a symlink or unreadable)"
        ) from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SecretFileError("secret file is not a regular file")
        if not str(p).startswith(DOCKER_SECRETS):
            if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise SecretFileError("secret file is readable by others; chmod 600")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise SecretFileError("secret file is not owned by the current user")
        if st.st_size > MAX_BYTES:
            raise SecretFileError("secret file is too large")
        with os.fdopen(fd, "r", closefd=False) as f:
            text = f.read(MAX_BYTES + 1).strip()
    finally:
        os.close(fd)
    if not text:
        raise SecretFileError("secret file is empty")
    return text
