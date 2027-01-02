"""scripts/console_qa.py finds everything by data-qa hooks. It needs a browser, so it is not part of `make check`: this keeps
it from rotting unseen by checking that every hook it names is still in the console's templates, and that it names nothing
by tag, id or wording."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.console.test_console import login

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = (ROOT / "scripts" / "console_qa.py").read_text()
FOLDER = ROOT / "hub" / "dashboard" / "templates"
SOURCE = "\n".join(p.read_text() for p in (ROOT / "hub").rglob("*.py"))
ALL = {p.relative_to(FOLDER).as_posix(): p.read_text() for p in FOLDER.rglob("*.html")}


def live_templates() -> str:
    """Only what can be rendered: named by the code, or pulled in by a template that is. A hook left in a dead file
    (console/room.html after the chat redesign) must not count."""
    live = {n for n in ALL if f'"{n}"' in SOURCE}
    todo = list(live)
    while todo:
        for n in re.findall(
            r"""{%\s*(?:include|extends|import|from)\s+["']([^"']+)["']""", ALL[todo.pop()]
        ):
            if n in ALL and n not in live:
                live.add(n)
                todo.append(n)
    return "\n".join(ALL[n] for n in sorted(live))


NAMED = set(re.findall(r"""\bq\(\s*["']([a-z-]+)["']""", SCRIPT))
# the two post results share one element: data-qa="post-{{ ok or err }}"
BUILT = {
    "post-ok": 'data-qa="post-{{',
    "post-err": 'data-qa="post-{{',
    "team-stop": 'data-qa="team-{{',
}


@pytest.mark.guard
def test_every_hook_the_browser_qa_uses_is_in_a_template_that_is_rendered():
    assert len(NAMED) > 20, "the script's hooks could not be read"
    live = live_templates()
    gone = sorted(n for n in NAMED if BUILT.get(n, f'data-qa="{n}"') not in live)
    assert gone == [], "scripts/console_qa.py looks for data-qa hooks the console no longer has"


async def test_the_pages_carry_the_hooks_that_are_there_before_any_script_runs(hub):
    await hub.make("cc-mini-dev")
    c = await login(hub)
    for path, hooks in (
        ("/dashboard", ("statusbar", "home", "home-command")),
        ("/dashboard/agents", ("agent-groups", "agent-details")),
        ("/dashboard/work", ("work-directives", "work-teams", "loose")),
        (
            "/dashboard/channels/room-general",
            ("rooms", "room-link", "feed", "post-form", "post-body", "post-send"),
        ),
        ("/dashboard/brain", ("brain",)),
        (
            "/dashboard/rules",
            ("rules-home", "preset", "rules-nav", "rules-table", "rules-state", "rules-jump"),
        ),
        (
            "/dashboard/rules?item=default",
            (
                "rules-add",
                "rules-title",
                "rule-applies",
                "rule-key",
                "rule-value",
                "rule-add",
                "rules-duplicate",
            ),
        ),
        ("/dashboard/rules?item=overnight-build", ("rules-days", "rules-when", "rules-switch")),
        ("/dashboard/rules?item=always", ("rules-floors",)),
        ("/dashboard/rules?item=exceptions", ("rules-exceptions",)),
        ("/dashboard/security", ("toggles",)),
        ("/dashboard/setup", ("setup-intro", "setup")),
    ):
        html = (await c.get(path)).text
        missing = [h for h in hooks if f'data-qa="{h}"' not in html]
        assert missing == [], (path, missing)
    work = (await c.get("/dashboard/work")).text
    # the filter form the refresh includes exists before the first fragment arrives (no console error on a visit)
    assert 'class="t-loosef" hidden' in work


@pytest.mark.guard
def test_the_browser_qa_selects_by_hook_only():
    clicks = re.findall(r"p\.(?:click|type_text)\(\s*([^,)]+)", SCRIPT)
    selected = re.findall(r"\b(?:appear|there|text_of)\(p, ([^,)]+)", SCRIPT)
    by_hand = [s for s in clicks + selected if re.match(r"""f?["'](?!\{q\()""", s)]
    assert by_hand == [], "select by q(<hook>), not by tag, id, href or wording"
    pages = SCRIPT[SCRIPT.index("PAGES: tuple") : SCRIPT.index("AGENTS = (")]
    assert not re.findall(r'"[#.][a-z][\w -]*"', pages)
