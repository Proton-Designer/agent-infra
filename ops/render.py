"""Render the launchd plists from integrations/launchd/prod/*.tmpl and validate the result."""

from __future__ import annotations

import plistlib
import re
from pathlib import Path
from xml.sax.saxutils import escape

from ops.paths import ALL_UNITS, LABEL_PREFIX, Layout

TEMPLATES = Path(__file__).resolve().parent.parent / "integrations" / "launchd" / "prod"
SECRETISH = re.compile(r"(token|password|passwd|secret|api[_-]?key|credential)", re.I)
PLACEHOLDER = re.compile(r"__[A-Z_]+__")


class RenderError(ValueError):
    pass


def label(unit: str) -> str:
    return f"{LABEL_PREFIX}.{unit}"


def render(unit: str, *, repo: Path, uv: str, lay: Layout, path_env: str) -> bytes:
    if unit not in ALL_UNITS:
        raise RenderError(f"unknown unit {unit!r}")
    tmpl = TEMPLATES / ("backup.plist.tmpl" if unit == "backup" else "service.plist.tmpl")
    values = {
        "__LABEL__": label(unit),
        "__NAME__": unit,
        "__REPO__": str(repo),
        "__UV__": uv,
        "__DATA__": str(lay.data),
        "__LOGS__": str(lay.logs),
        "__PATH__": path_env,
    }
    for k, v in values.items():
        if k in ("__REPO__", "__UV__", "__DATA__", "__LOGS__") and not v.startswith("/"):
            raise RenderError(f"{k} must be an absolute path")
    text = tmpl.read_text()
    for k, v in values.items():
        text = text.replace(k, escape(v))
    out = text.encode()
    validate(unit, out)
    return out


def validate(unit: str, data: bytes) -> dict:
    """Raise RenderError unless the plist is safe to install: parses, fully rendered, absolute
    program/paths, no secret-looking environment, nothing bound beyond loopback."""
    if PLACEHOLDER.search(data.decode()):
        raise RenderError("unrendered placeholder left in the plist")
    try:
        pl = plistlib.loads(data)
    except Exception as e:
        raise RenderError(f"not a valid plist: {type(e).__name__}") from None
    if pl.get("Label") != label(unit):
        raise RenderError("wrong label")
    args = pl["ProgramArguments"]
    if not args[0].startswith("/") or not pl["WorkingDirectory"].startswith("/"):
        raise RenderError("program and working directory must be absolute")
    for k in ("StandardOutPath", "StandardErrorPath"):
        if not pl[k].startswith("/"):
            raise RenderError("log paths must be absolute")
    for k, v in (pl.get("EnvironmentVariables") or {}).items():
        if SECRETISH.search(k) or SECRETISH.search(str(v)):
            raise RenderError(f"secret-looking environment entry {k!r}: secrets never go in plists")
    flat = " ".join(str(a) for a in args)
    if "0.0.0.0" in data.decode() or "::" in flat:
        raise RenderError("services must bind 127.0.0.1 only")
    if unit != "backup":
        if not (pl.get("RunAtLoad") is True and pl.get("KeepAlive") is True):
            raise RenderError("services need RunAtLoad and KeepAlive")
        if int(pl.get("ThrottleInterval", 0)) < 10:
            raise RenderError("ThrottleInterval too small")
    else:
        if "StartCalendarInterval" not in pl:
            raise RenderError("backup needs StartCalendarInterval")
    return pl
