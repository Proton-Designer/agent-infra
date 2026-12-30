"""Ayman 2026-12-01: with the cursor over a pipeline column or a chat, the wheel scrolls that box first, and the PAGE once the box
has nothing (more) to scroll. `overscroll-behavior: contain` on a box stops that hand-off even when the box is empty.

The one exception, Ayman 2026-12-29: the floating owner menu (`.n-pop`, a popover) lies OVER the page, and the page moving behind it
when its list ended was the glitch he reported. Only that rule; every box that is part of a page stays as above."""

from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "hub" / "dashboard" / "static"
FLOATING = ("board-next.css", ".n-pop{")  # 2026-12-29: see above


@pytest.mark.guard
def test_no_console_scroll_box_traps_the_wheel():
    trapped = [
        (css.name, n, line)
        for css in sorted(STATIC.glob("*.css"))
        for n, line in enumerate(css.read_text().splitlines(), 1)
        if "overscroll-behavior" in line.replace(" ", "")
        and (
            "overscroll-behavior:contain" in line.replace(" ", "")
            or "overscroll-behavior:none" in line.replace(" ", "")
        )
    ]
    allowed = [t for t in trapped if (t[0], t[2][: len(FLOATING[1])]) == FLOATING]
    others = [f"{name}:{n}" for name, n, line in trapped if (name, n, line) not in allowed]
    assert len(allowed) <= 1 and others == [], (
        f"these scroll boxes keep the wheel from reaching the page: {others}"
    )
