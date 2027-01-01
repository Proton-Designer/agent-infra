"""The start of a message as one line: plain words, no Markdown marks, and what only looks like a mark stays. One helper
(hub/console/text.py); the browser's copy is held to the same cases in test_small_ui_browser.py."""

from __future__ import annotations

import pytest

from hub.agents import service as agents
from hub.console.text import oneline, unmarked
from tests.console.test_board_settings import put
from tests.console.test_console import login

# (as written, as one line shows it)
CASES = [
    ("**Tasks can now wait:** https://hub.example - **How:** open a task", "Tasks can now wait: https://hub.example - How: open a task"),
    ("## Release\nrun `make handin` first", "Release\nrun make handin first"),
    ("see [the page](https://example.com/a_(b)) today", "see the page today"),
    ("![a picture](https://example.com/x.png) attached", "a picture attached"),
    ("**Tasks can now", "Tasks can now"),
    ("- **Tasks can now", "- Tasks can now"),
    ("half a mark: **Tasks can now…", "half a mark: Tasks can now…"),
    ("(**bold**) and \"**quoted**\"", "(bold) and \"quoted\""),
    # looks like a mark and is not one: it stays as it is
    *(
        (x, x)
        for x in (
            "hub/**/*.py",
            "src/**/*.py and tests/**/*.py",
            "**/*.js under src/**",
            "def f(*args, **kwargs)",
            "call f(**opts) twice",
            "**kwargs are passed on…",
            "call f(**Opts) now…",
            'grep -r "**" .',
            "a**b and c**d",
            "and the other half** of it",
        )
    ),
    ("cut link [the page](https://exam", "cut link the page"),
    ("an open `backtick", "an open backtick"),
    ("```python\nprint(1)\n```", "\nprint(1)\n"),
    ("two **PR**s are ~~not~~ open \U0001f389", "two PRs are not open \U0001f389"),
    ("2*3, 2**10 and snake_case with a lone * and __init__", "2*3, 2**10 and snake_case with a lone * and __init__"),
    ("keep `**kwargs` and `2**3` as written", "keep **kwargs and 2**3 as written"),
    ("ask #general about issue #4 [sic](x)", "ask #general about issue #4 [sic](x)"),
    ("**", "**"),  # nothing would be left: the text itself
    ("``` \n```", "``` \n```"),
]  # fmt: skip


@pytest.mark.parametrize(("written", "plain"), CASES)
def test_marks_go_and_the_words_stay(written: str, plain: str) -> None:
    assert unmarked(written) == plain


def test_it_strips_before_it_cuts() -> None:
    assert oneline("**abcdefgh** and more", 10) == "abcdefgh …"
    assert oneline("a\n\n  b", 10) == "a b"
    assert oneline(None, 10) == ""
    assert "[hidden U+202E]" in oneline("**x\u202ey**", 40)


@pytest.mark.asyncio
async def test_needs_you_and_the_chat_list_show_plain_words(hub) -> None:
    made = await agents.create_permanent(
        hub.db, "test", id="pal", kind="sdk_worker", tier="local", scopes=["hub:read", "hub:send"]
    )
    said = "**Tasks can now wait:** see [the page](https://example.com/p). **How:** open `one` and read 2**10"
    r = await hub.client.post(
        "/v1/dm/ayman/messages", headers=hub.h(made.token), json={"body": said}
    )
    assert r.status_code == 201, r.text
    await put(hub, "board_mode", "on")
    c = await login(hub)
    home = (await c.get("/dashboard")).text
    assert "Tasks can now wait: see the page. How: open one and read 2**10" in home
    assert "**Tasks" not in home.split('data-qa="needs-card"')[1].split("</section>")[0]
    chats = (await c.get("/dashboard/channels")).text
    assert "Tasks can now wait: see the page." in chats
    # the message itself keeps its formatting
    row = await hub.db.fetchone("SELECT body FROM messages WHERE sender_id='pal'")
    assert row["body"] == said
