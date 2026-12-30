"""Ayman 2026-12-01: with the cursor over a pipeline column or a chat, the wheel scrolls that box first, and the PAGE once the box
has nothing (more) to scroll. `overscroll-behavior: contain` on a box stops that hand-off even when the box is empty."""

from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "hub" / "dashboard" / "static"


@pytest.mark.guard
def test_no_console_scroll_box_traps_the_wheel():
    trapped = [
        f"{css.name}:{n}"
        for css in sorted(STATIC.glob("*.css"))
        for n, line in enumerate(css.read_text().splitlines(), 1)
        if "overscroll-behavior" in line.replace(" ", "")
        and (
            "overscroll-behavior:contain" in line.replace(" ", "")
            or "overscroll-behavior:none" in line.replace(" ", "")
        )
    ]
    assert trapped == [], f"these scroll boxes keep the wheel from reaching the page: {trapped}"
