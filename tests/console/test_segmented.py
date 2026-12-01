"""SEGMENTED-UI: one control for choosing among options. In a real browser, on a throwaway hub, every option of every group is
clicked (desktop and phone) and no button may change size or place."""

from __future__ import annotations

import re
import shutil
import tempfile
import urllib.request
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_soft_nav import qa

STATIC = Path(__file__).resolve().parents[2] / "hub" / "dashboard" / "static"


def test_the_control_is_styled_in_one_place():
    # a second sheet restyling the control is how "Online Offline" lost its room: whichever screen was visited last won
    own = re.compile(
        r"(?:^|[},])\s*\.(?:seg|lchips|dr-tabs|ny-sort)\b[^{},]*(?:button|span)[^{}]*\{", re.M
    )
    found = {p.name for p in STATIC.glob("*.css") if own.search(p.read_text())}
    assert found <= {"os.css", "teams.css"}, found
    assert re.findall(r"\.seg\b[^{}]*\{[^}]*\}", (STATIC / "teams.css").read_text()) == [
        ".seg.wide { margin-bottom:12px; }",
        ".seg label > span { display:block; box-sizing:border-box; width:100%; text-align:center; white-space:nowrap; }",
        ".seg { flex:none; white-space:nowrap; }",
    ]


def test_clicking_any_option_of_any_group_moves_nothing():
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="seg-qa-")).resolve()
    hub = browser = page = None
    try:
        db, port, cdp = tmp / "hub.db", qa.free_port(), qa.free_port()
        assert port != qa.PROD_PORT
        owner = qa.hub_cli(tmp, db, "init")
        tokens = {
            a: qa.hub_cli(
                tmp,
                db,
                "agent",
                "create",
                a,
                "--kind",
                k,
                "--tier",
                t,
                *(["--machine", m] if m else []),
            )
            for a, k, t, m in qa.AGENTS
        }
        hub = qa.start_hub(tmp, db, port)
        base = f"http://127.0.0.1:{port}"
        qa.wait_for(
            lambda: urllib.request.urlopen(base + "/healthz", timeout=2).status == 200,
            40,
            "the hub",
        )
        qa.seed(base, db, owner, tokens)
        browser = qa.start_browser(exe, tmp, cdp)
        up = f"http://127.0.0.1:{cdp}/json/version"
        qa.wait_for(lambda: urllib.request.urlopen(up, timeout=2).status == 200, 30, "the browser")
        page = qa.Page(cdp)
        page.origin = base
        qa.login(page, base, owner)
        results = qa.seg_steps(page, base, None)
    finally:
        if page is not None:
            page.close()
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
    assert len(results) == 2 * (len(qa.SEG_GROUPS) + 1)  # each group, and the layout/filter pair
    assert [f"{r.page} {r.size}: {r.problems}" for r in results if not r.ok] == []
