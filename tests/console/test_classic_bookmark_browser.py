"""In a real browser: bookmarks of the first dashboard, which is gone, lead to where its parts are now."""

import pytest

from tests.console.browser_page import find_browser

pytestmark = pytest.mark.serial


def test_a_bookmark_of_the_connections_lands_on_them():
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    from tests.console.test_chat_follow import qa
    from tests.console.test_live_reconnect import READY_S, _live_page

    with _live_page(1280, 900, False) as x:
        for path, lands in (
            ("/dashboard/classic", "/dashboard"),
            ("/dashboard/classic#oauth-section", "/dashboard/security#oauth-section"),
        ):
            x.page.goto(x.base + path, 1.0)
            where = f"location.pathname + location.hash === '{lands}' && document.readyState === 'complete'"
            qa.until(x.page, where, f"{path} to lead to {lands}", READY_S)
