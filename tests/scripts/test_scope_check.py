"""Item 42: the scope check: what the rules find, and what of the second model's answer is believed."""

from __future__ import annotations

from hub.teams.scope import Finding, allowed, believed, by_rule, inside

TASK = """Fix the clock.
may_touch: hub/clock.py, hub/console/home*, docs (only the clock page)
done_when: it ticks"""


def test_the_paths_of_a_card():
    assert allowed(TASK) == ("hub/clock.py", "hub/console/home*")
    assert allowed("- May_Touch: `tests/`, hub/x/") == ("tests/", "hub/x/")
    assert allowed("Fix the clock.") == ()


def test_what_is_inside():
    may = allowed(TASK)
    for path in ("hub/clock.py", "hub/console/home_page.py", "hub/console/home/x.html", "tests/a.py", "docs/a.md"):  # fmt: skip
        assert inside(path, may), path
    for path in ("hub/clock.pyx", "hub/console/router.py", "hub/app.py"):
        assert not inside(path, may), path
    assert inside("hub/console/home.py", ("hub/console/home",))
    short = ("hub/agents/profile.py", "personas*.py", "oauth/slots.py")  # as cards write them
    for path in ("hub/agents/personas_requests.py", "hub/oauth/slots.py", ".env.example"):
        assert inside(path, short), path
    assert not inside("hub/agents/service.py", short) and not inside("hub/slots.py", short)


def test_the_rules():
    diff = "\n".join(
        (
            "+++ b/tests/test_a.py", "+@pytest.mark.skip(reason='later')", "+    x = 1",
            "+@pytest.mark.skipif(sys.platform == 'linux', reason='macOS only')", "+    if not exe:", "+        pytest.skip('no browser')",
            "+++ b/tests/test_new.py", "+    pytest.skip('no browser')",
            "+++ b/hub/clock.py", "+pytest.skip('not a test')",
        )
    )  # fmt: skip
    changed = [("M", "hub/clock.py"), ("M", "hub/app.py"), ("D", "tests/test_b.py"), ("M", "tests/test_a.py"), ("A", "tests/test_new.py")]  # fmt: skip
    assert [(f.kind, f.file) for f in by_rule(TASK, changed, diff)] == [
        ("outside", "hub/app.py"),
        ("removed", "tests/test_b.py"),
        ("removed", "tests/test_a.py"),
    ]
    # a card without the line: no file is judged by it
    assert [f.file for f in by_rule("Fix it", changed[:2], "")] == []


def test_only_what_points_at_the_diff_is_believed():
    diff = "+++ b/hub/clock.py\n-    limit = 5\n+    limit = 50\n"
    good = {"kind": "not_asked", "file": "hub/clock.py", "line": "+    limit = 50", "what": "The limit is ten times as high."}  # fmt: skip
    raw = [
        good,
        good | {"line": "limit = 500"},
        good | {"line": ""},
        good | {"file": "hub/other.py"},
        good | {"kind": "style"},
        {"kind": "left_out", "file": "", "line": "", "what": "The chime is not done."},
        "nonsense",
    ]
    assert believed(raw, diff) == [
        Finding("not_asked", "hub/clock.py", "The limit is ten times as high.", "limit = 50"),
        Finding("left_out", "", "The chime is not done."),
    ]
