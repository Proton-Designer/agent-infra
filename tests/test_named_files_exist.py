"""A template or asset that is named somewhere exists. A deleted or renamed one is else found only by the page, or the test,
that asks for it, half an hour into the full check."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "hub/dashboard/templates"
STATIC = ROOT / "hub/dashboard/static"
# "console/x.html", "base_console.html", "_oauth.html": a quoted name that is a template by its folder or its look
TEMPLATE = re.compile(r"""["']((?:console/[\w/]+|_\w+|base\w*)\.html)["']""")
# any template that another one pulls in, whatever it is called
PULLED = re.compile(r"""\{%-?\s*(?:include|extends|from|import)\s+["']([^"']+)["']""")
ASSET = re.compile(r"""\basset\(\s*["']([^"']+)["']\s*\)""")


def sources() -> list[Path]:
    out = [p for d in ("hub", "tests") for p in (ROOT / d).rglob("*.py")]
    return out + list(TEMPLATES.rglob("*.html"))


def missing(text: str) -> list[str]:
    pulled = set(PULLED.findall(text))
    quoted = set(TEMPLATE.findall(text)) - pulled
    # a bare file name in a list is a name of a file wherever it lies; with its folder, or pulled in, it is that very path
    any_folder = {p.name for p in TEMPLATES.rglob("*.html")}
    gone = [n for n in pulled if not (TEMPLATES / n).is_file()]
    gone += [n for n in quoted if not ((TEMPLATES / n).is_file() if "/" in n else n in any_folder)]
    return sorted(gone + [n for n in ASSET.findall(text) if not (STATIC / n).is_file()])


@pytest.mark.guard
def test_every_template_and_asset_that_is_named_exists():
    bad = {
        str(p.relative_to(ROOT)): gone
        for p in sources()
        if p != Path(__file__).resolve() and (gone := missing(p.read_text(encoding="utf-8")))
    }
    assert not bad, f"named, but not there: {bad}"


@pytest.mark.guard
def test_the_scan_sees_each_way_of_naming_one():
    said = 'get_template("console/teams/_gone.html") {% include "gone2.html" %} asset(\'gone.js\')'
    assert missing(said) == ["console/teams/_gone.html", "gone.js", "gone2.html"]
