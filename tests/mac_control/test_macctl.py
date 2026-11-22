"""macctl step grammar and output budget (no driver calls: the driver is stubbed)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[2] / "mac-control" / "bin" / "macctl"


def load():
    loader = importlib.machinery.SourceFileLoader("macctl", str(PATH))
    spec = importlib.util.spec_from_loader("macctl", loader)
    assert spec is not None
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


def test_step_grammar_maps_to_driver_steps_with_post_action_wait_none():
    m = load()
    assert m.parse_step("click:button:7") == {
        "click": {"role": "AXButton", "name": "7", "post_action_wait": "none"}
    }
    assert m.parse_step("click:any:OK")["click"] == {"name": "OK", "post_action_wait": "none"}
    assert m.parse_step("type:textarea:a:b c") == {
        "type_text": {"role": "AXTextArea", "text": "a:b c"}
    }
    assert m.parse_step("set:textfield:Email:a@b.c") == {
        "set_value": {"role": "AXTextField", "name": "Email", "value": "a@b.c"}
    }
    assert m.parse_step("key:a:cmd+shift") == {
        "press_key": {"key": "a", "modifiers": ["cmd", "shift"]}
    }
    assert m.parse_step("hotkey:cmd+n") == {"hotkey": {"keys": ["cmd", "n"]}}
    assert m.parse_step("expect:Thanks") == {"expect": {"text": "Thanks"}}
    with pytest.raises(SystemExit):
        m.parse_step("shout:loudly")


def test_do_prints_a_compact_result_and_caps_the_diff(monkeypatch, capsys):
    m = load()
    seen = {}

    def fake_call(tool, args=None, timeout=90):
        seen[tool] = args
        if tool == "run_steps":
            return {
                "ok": True,
                "steps": [{"index": 0, "tool": "click", "ok": True, "message": "x" * 5000}],
                "observation": {"state": {"tree_diff": "~ row\n" * 2000}},
            }
        raise AssertionError(tool)

    monkeypatch.setattr(m, "call", fake_call)
    monkeypatch.setattr(m, "_window", lambda app, strict=False: {"pid": 1, "window_id": 2})
    m.cmd_do(["Calculator", "click:button:7", "--fg"])
    out = capsys.readouterr().out
    assert len(out) < m.CAP + 200 and "x" * 50 not in out  # step messages only shown on failure
    a = seen["run_steps"]
    assert a["delivery_mode"] == "foreground" and a["observe"]["include_screenshot"] is False
    assert a["steps"][0]["click"]["post_action_wait"] == "none"


def test_apps_lists_only_running_apps(monkeypatch, capsys):
    m = load()
    monkeypatch.setattr(
        m,
        "call",
        lambda *a, **k: {
            "apps": [
                {"name": "Finder", "pid": 1, "running": True},
                {"name": "Pages", "pid": 0, "running": False},
            ]
        },
    )
    m.cmd_apps([])
    assert capsys.readouterr().out == "Finder 1\n"


def test_session_label_is_per_controller_and_sanitised(monkeypatch):
    monkeypatch.delenv("MACCTL_SESSION", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    assert load().SESSION == "macctl"
    monkeypatch.setenv("TMUX_PANE", "%12")
    assert load().SESSION == "macctl-12"  # one agent per tmux pane: no shared tokens
    monkeypatch.setenv("MACCTL_SESSION", "eng2 /../x;rm")
    assert load().SESSION == "eng2..xrm"


def test_a_second_controller_fails_clearly_instead_of_interleaving(monkeypatch, tmp_path, capsys):
    import fcntl
    import os

    monkeypatch.setenv("MACCTL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MACCTL_LOCK_WAIT_S", "0.3")
    monkeypatch.setenv("MACCTL_SESSION", "agent-b")
    m = load()
    (tmp_path / "owner.json").write_text('{"label": "agent-a", "at": 0}')
    fd = os.open(tmp_path / "desktop.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # agent-a is mid-action
    try:
        with pytest.raises(SystemExit) as e, m.Desktop():
            pass
        assert "desktop busy" in str(e.value) and "agent-a" in str(e.value)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    with m.Desktop():  # free again
        pass


def test_a_different_controller_acting_recently_is_noted(monkeypatch, tmp_path, capsys):
    import time

    monkeypatch.setenv("MACCTL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MACCTL_SESSION", "agent-b")
    m = load()
    (tmp_path / "owner.json").write_text(f'{{"label": "agent-a", "at": {time.time() - 5}}}')
    with m.Desktop():
        pass
    assert "controller agent-a acted" in capsys.readouterr().out
    with m.Desktop():  # now it is our own record: silent
        pass
    assert capsys.readouterr().out == ""


def _web_stub(m, monkeypatch, *, email_replace_works: bool, checked: str = "false"):
    """A fake browser: one email textbox and one checkbox, driven through the real helpers."""
    state = {"email": "", "checked": checked, "typed": []}

    def fake_call(tool, args=None, timeout=90):
        a = args or {}
        if tool == "get_browser_state":
            q = a.get("query", "")
            rows = []
            if "Email" in q:
                rows.append(
                    {
                        "ref": "p1:0",
                        "role": "textbox",
                        "name": "Email",
                        "value": state["email"] or None,
                    }
                )
            if "agree" in q:
                rows.append(
                    {
                        "ref": "p1:1",
                        "role": "checkbox",
                        "name": "I agree",
                        "states": {"checked": state["checked"]},
                    }
                )
            return {"status": "ok", "refs": rows}
        if tool == "browser_type":
            state["typed"].append(a["replace"])
            if (
                a["replace"] and not email_replace_works
            ):  # the measured type=email behaviour: a refusal
                return {
                    "status": "refused",
                    "refusal": {"code": "browser_action_unavailable", "hint": "no"},
                }
            state["email"] = a["text"] if a["replace"] else state["email"] + a["text"]
            return {"status": "ok"}
        if tool == "browser_click":
            state["checked"] = "true" if state["checked"] == "false" else "false"
            return {"status": "ok"}
        raise AssertionError(tool)

    monkeypatch.setattr(m, "call", fake_call)
    return state


ST = {"pid": 1, "window_id": 2, "target_id": "t", "tab_id": "b"}


def test_web_type_falls_back_when_replace_is_silently_ignored(monkeypatch):
    m = load()
    state = _web_stub(m, monkeypatch, email_replace_works=False)
    r = {"ref": "p1:0", "role": "textbox", "name": "Email"}
    assert m.web_set_text(ST, r, "a@b.c") == "a@b.c"
    assert state["typed"] == [True, False]  # tried replace, saw it empty, inserted, verified


def test_web_type_fails_loudly_when_the_value_never_lands(monkeypatch):
    m = load()
    _web_stub(m, monkeypatch, email_replace_works=False)
    monkeypatch.setattr(
        m, "_read_back", lambda st, r: {"role": "textbox", "name": "Email", "value": "wrong"}
    )
    with pytest.raises(SystemExit, match="reads back 'wrong'"):
        m.web_set_text(ST, {"ref": "p1:0", "role": "textbox", "name": "Email"}, "a@b.c")


def test_web_fill_checkbox_state_is_a_string_not_a_bool(monkeypatch, capsys):
    m = load()
    state = _web_stub(m, monkeypatch, email_replace_works=True, checked="false")
    monkeypatch.setattr(m, "web_state", lambda fresh=False: ST)
    m.cmd_web(["fill", "I agree=on"])
    assert state["checked"] == "true" and "I agree = on" in capsys.readouterr().out
    m.cmd_web(["fill", "I agree=on"])  # already on: must not toggle it off
    assert state["checked"] == "true"


def test_web_resolve_reports_ambiguity_with_candidates(monkeypatch):
    m = load()
    rows = [
        {"ref": f"p1:{i}", "role": "button", "name": f"Save {i}", "visibility": "in_viewport"}
        for i in range(3)
    ]
    monkeypatch.setattr(m, "call", lambda *a, **k: {"status": "ok", "refs": rows})
    with pytest.raises(SystemExit, match="3 matches"):
        m.web_resolve(ST, "Save")
    assert m.web_resolve(ST, "p9:1")["ref"] == "p9:1"  # a literal ref passes through


# ---- review fixes (eng2 r1): B1 refusals fail, B2 masking, S1 unverified, S2 isolation, S3 wipe -------

REFUSALS = [
    {"status": "refused", "refusal": {"code": "window_not_key", "hint": "front the window"}},
    {"status": "refused", "code": "browser_consent_required"},
    {"effect": "refused", "error": {"code": "browser_ref_stale", "hint": "re-snapshot"}},
]


@pytest.mark.parametrize("resp", REFUSALS)
def test_refused_driver_calls_fail_with_code_not_success(monkeypatch, resp):
    m = load()
    monkeypatch.setattr(m, "call", lambda *a, **k: resp)
    with pytest.raises(SystemExit) as e:
        m.wcall("browser_click", {"ref": "p1:0"})
    msg = str(e.value)
    assert "refused" in msg and len(msg) < 260


def test_click_refusal_is_not_printed_as_ok(monkeypatch, capsys):
    m = load()
    monkeypatch.setattr(m, "web_state", lambda fresh=False, persist=False: ST)
    rows = [{"ref": "p1:0", "role": "button", "name": "Send", "visibility": "in_viewport"}]

    def fake(tool, args=None, timeout=90):
        if tool == "get_browser_state":
            return {"status": "ok", "refs": rows}
        return REFUSALS[0]

    monkeypatch.setattr(m, "call", fake)
    with pytest.raises(SystemExit):
        m.cmd_web(["click", "Send"])
    assert "ok click" not in capsys.readouterr().out


def test_click_without_expect_says_not_verified_and_expect_proves_effect(monkeypatch, capsys):
    m = load()
    monkeypatch.setattr(m, "web_state", lambda fresh=False, persist=False: ST)
    page = {"text": "before"}

    def fake(tool, args=None, timeout=90):
        if tool == "get_browser_state":
            q = (args or {}).get("query", "")
            if q == "Send":
                return {"status": "ok", "refs": [{"ref": "p1:0", "role": "button", "name": "Send"}]}
            return {
                "status": "ok",
                "refs": [],
                "content_refs": [{"ref": "p1:1", "role": "statictext", "name": page["text"]}],
            }
        if tool == "browser_click":
            page["text"] = "done"
            return {"status": "ok"}
        raise AssertionError(tool)

    monkeypatch.setattr(m, "call", fake)
    m.cmd_web(["click", "Send"])
    assert "NOT verified" in capsys.readouterr().out
    page["text"] = "before"
    m.cmd_web(["click", "Send", "--expect", "done"])
    assert "ok click" in capsys.readouterr().out
    page["text"] = "before"
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    monkeypatch.setattr(m.time, "time", iter(range(0, 1000, 2)).__next__)  # no waiting
    # a click whose effect never shows must FAIL when --expect is given
    monkeypatch.setattr(
        m,
        "call",
        lambda t, a=None, timeout=90: (
            {"status": "ok", "refs": [{"ref": "p1:0", "role": "button", "name": "Send"}]}
            if (a or {}).get("query") == "Send"
            else {"status": "ok", "refs": [], "content_refs": []}
        ),
    )
    with pytest.raises(SystemExit, match="not on page"):
        m.cmd_web(["click", "Send", "--expect", "done"])


def test_secret_fields_are_masked_everywhere_they_are_printed(monkeypatch, capsys):
    m = load()
    state = {"v": None}

    def fake(tool, args=None, timeout=90):
        if tool == "get_browser_state":
            return {
                "status": "ok",
                "refs": [
                    {"ref": "p1:0", "role": "textbox", "name": "Password", "value": state["v"]}
                ],
            }
        if tool == "browser_type":
            state["v"] = (args or {})["text"]
            return {"status": "ok"}
        raise AssertionError(tool)

    monkeypatch.setattr(m, "call", fake)
    monkeypatch.setattr(m, "web_state", lambda fresh=False, persist=False: ST)
    m.cmd_web(["type", "Password", "hunter2"])
    m.cmd_web(["fill", "Password=hunter2"])
    m.cmd_web(["find", "Password"])
    out = capsys.readouterr().out
    assert "hunter2" not in out and "7 chars" in out


def test_long_values_masked_when_unsure_and_plain_fields_shown():
    m = load()
    assert m._shown("Name", "Ada") == "Ada"
    assert "chars" in m._shown("Name", "x" * 100)
    for n in ("Password", "API key", "One-time code", "Card number", "CVV", "Auth token"):
        assert "chars" in m._shown(n, "abc"), n


def test_urls_print_without_query_or_fragment():
    m = load()
    assert m._safe_url("https://a.example/p/x?token=SECRET&otp=1#frag") == "https://a.example/p/x"
    assert "SECRET" not in m._safe_url("https://a.example/?token=SECRET")


def test_unreadable_value_is_a_failure_unless_explicitly_accepted(monkeypatch):
    m = load()
    monkeypatch.setattr(m, "wcall", lambda *a, **k: {"status": "ok"})
    monkeypatch.setattr(m, "_read_back", lambda st, r: None)
    r = {"ref": "p1:0", "role": "textbox", "name": "Email"}
    with pytest.raises(SystemExit, match="UNVERIFIED"):
        m.web_set_text(ST, r, "a@b.c")
    assert m.web_set_text(ST, r, "a@b.c", verify=False) == "(unverified)"


def test_select_that_cannot_be_read_back_is_unverified(monkeypatch):
    m = load()
    monkeypatch.setattr(m, "_read_back", lambda st, r: {"value": "red"})
    with pytest.raises(SystemExit, match="reads 'red'"):
        m._web_verify_value(ST, {"role": "combobox", "name": "Colour"}, "green")
    monkeypatch.setattr(m, "_read_back", lambda st, r: None)
    with pytest.raises(SystemExit, match="UNVERIFIED"):
        m._web_verify_value(ST, {"role": "combobox", "name": "Colour"}, "green")


def test_prepare_args_are_isolated_only(monkeypatch):
    m = load()
    for persist, mode in ((False, "isolated_new"), (True, "isolated_named")):
        a = m.prepare_args(persist)
        assert a["allow_launch"] is True and a["profile"]["mode"] == mode
        assert "strategy" not in a and "pid" not in a and "existing_profile" not in str(a)
    assert m.prepare_args(True)["profile"]["name"] == m.profile_name()


def test_web_state_refuses_a_prepare_that_is_not_a_driver_owned_isolated_launch(
    monkeypatch, tmp_path
):
    m = load()
    monkeypatch.setattr(m, "WEB_STATE", tmp_path / "s.json")
    monkeypatch.setattr(m, "LOCK_DIR", tmp_path)
    for bad in (
        {"prepared": True, "prepared_pid": 5, "action": "attached_existing_profile"},
        {
            "prepared": True,
            "prepared_pid": 5,
            "action": "launched_isolated_browser",
        },  # no lifecycle owner
    ):
        monkeypatch.setattr(
            m, "call", lambda t, a=None, timeout=90, bad=bad: bad if t == "browser_prepare" else {}
        )
        with pytest.raises(SystemExit, match="isolated launch|refused"):
            m.web_state(fresh=True)


def test_wipe_only_deletes_inside_the_driver_profile_folder(monkeypatch, tmp_path):
    m = load()
    monkeypatch.setattr(m, "PROFILES", tmp_path / "profiles")
    (tmp_path / "profiles" / m.profile_name()).mkdir(parents=True)
    (tmp_path / "profiles" / "someone-else").mkdir()
    m._wipe_profile()
    assert not (tmp_path / "profiles" / m.profile_name()).exists()
    assert (tmp_path / "profiles" / "someone-else").exists()


def test_profile_name_rejects_dots_only(monkeypatch):
    m = load()
    monkeypatch.setattr(m, "WEB_SESSION", "...")
    with pytest.raises(SystemExit, match="unsafe"):
        m.profile_name()


def test_menu_scroll_pick_steps_and_diff_noise_trim():
    m = load()
    assert m.parse_step("menu:File > Save As...") == {
        "invoke_menu": {"path": ["File", "Save As..."]}
    }
    assert m.parse_step("scroll:down:5") == {
        "scroll": {"direction": "down", "amount": 5, "post_action_wait": "none"}
    }
    steps = m.expand_step("pick:popup:Size:Large")
    assert [next(iter(s)) for s in steps] == ["click", "click", "expect"]
    assert steps[1]["click"]["name"] == "Large"
    assert steps[2]["expect"]["value_contains"] == "Large"  # the pick is verified, not assumed
    with pytest.raises(SystemExit, match="whole number"):
        m.parse_step("scroll:down:abc")
    noisy = 'since s1: 1 added, 2 changed, 3 removed. Use tokens\n+ [1] AXButton "OK"\n~ [23] AXMenuBarItem "Help"\n⚠️ PARTIAL TREE: x\n- [11] AXButton (6)\nreindexed: [1-2]'
    assert m.compact_diff(noisy) == 'diff +1 ~2 -3\n+ [1] AXButton "OK"'


def test_px_refusal_and_bad_input_fail_without_claiming_success(monkeypatch, capsys):
    m = load()
    monkeypatch.setattr(m, "_window", lambda app, strict=False: {"pid": 1, "window_id": 2})

    def fake(tool, args=None, timeout=90):
        if tool == "click":
            return {"code": "screenshot_context_missing", "reason": "no_screenshot"}
        return {"status": "ok"}

    monkeypatch.setattr(m, "call", fake)
    with pytest.raises(SystemExit, match="px click refused"):
        m.cmd_px(["Preview", "click", "5", "5"])
    assert "sent px" not in capsys.readouterr().out
    with pytest.raises(SystemExit, match="usage"):
        m.cmd_px(["Preview", "wiggle", "1", "2"])
    with pytest.raises(SystemExit, match="numbers"):
        m.cmd_px(["Preview", "click", "a", "b"])


def test_px_takes_a_screenshot_first_then_acts_in_the_same_session(monkeypatch):
    m = load()
    seen = []
    monkeypatch.setattr(m, "_window", lambda app, strict=False: {"pid": 1, "window_id": 2})
    monkeypatch.setattr(m, "cmd_look", lambda argv: None)
    monkeypatch.setattr(
        m, "call", lambda tool, args=None, timeout=90: seen.append(tool) or {"status": "ok"}
    )
    m.cmd_px(["Preview", "click", "5", "5"])
    assert seen == ["get_window_state", "click"]


def test_main_window_is_the_biggest_not_the_newest(monkeypatch):
    m = load()
    ws = [
        {
            "pid": 1,
            "window_id": 9,
            "title": "helper",
            "is_on_screen": True,
            "bounds": {"width": 40, "height": 102},
        },
        {
            "pid": 1,
            "window_id": 3,
            "title": "Calculator",
            "is_on_screen": True,
            "bounds": {"width": 230, "height": 408},
        },
    ]
    monkeypatch.setattr(m, "call", lambda *a, **k: {"windows": ws})
    assert m._window("Calculator")["window_id"] == 3


def test_safari_style_window_not_on_screen_is_still_found(monkeypatch):
    m = load()
    ws = [
        {
            "pid": 1,
            "window_id": 4,
            "title": "t",
            "is_on_screen": False,
            "on_current_space": True,
            "bounds": {"width": 9, "height": 9},
        }
    ]
    monkeypatch.setattr(m, "call", lambda *a, **k: {"windows": ws})
    assert m._window("Safari")["window_id"] == 4


# ---- eng1 r2 review: B3 window pinning, masking by row, diff scope, persist, menu refusals -------------

WS = [
    {"pid": 1, "window_id": 10, "title": "Ayman's doc", "bounds": {"width": 900, "height": 700}},
    {
        "pid": 1,
        "window_id": 11,
        "title": "macctl-scratch-42",
        "bounds": {"width": 500, "height": 400},
    },
]


def _with_windows(m, monkeypatch, ws=WS):
    monkeypatch.setattr(
        m, "call", lambda *a, **k: {"windows": [dict(w, is_on_screen=True) for w in ws]}
    )
    monkeypatch.setitem(m.WANT, "title", None)
    monkeypatch.setitem(m.WANT, "window", None)


def test_reads_without_a_selector_note_the_ambiguity_but_acting_refuses(monkeypatch, capsys):
    m = load()
    _with_windows(m, monkeypatch)
    assert m._window("TextEdit")["window_id"] == 10  # read-only: biggest window, with a warning
    assert "Pin yours with --title" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="2 windows and none was pinned"):
        m._window("TextEdit", strict=True)
    monkeypatch.setitem(m.WANT, "title", "scratch")
    assert m._window("TextEdit", strict=True)["window_id"] == 11  # pinned: allowed


def test_do_and_px_refuse_to_act_on_an_unpinned_multi_window_app(monkeypatch):
    m = load()
    _with_windows(m, monkeypatch)
    acted = []
    real = m.call
    monkeypatch.setattr(
        m, "call", lambda t, a=None, timeout=90: acted.append(t) or real(t, a, timeout)
    )
    with pytest.raises(SystemExit, match="none was pinned"):
        m.cmd_do(["TextEdit", "click:button:OK"])
    with pytest.raises(SystemExit, match="none was pinned"):
        m.cmd_px(["TextEdit", "click", "5", "5"])
    assert acted == ["list_windows", "list_windows"]  # nothing was clicked


def test_title_selector_pins_the_window_you_created_and_never_falls_back(monkeypatch):
    m = load()
    _with_windows(m, monkeypatch)
    monkeypatch.setitem(m.WANT, "title", "scratch-42")
    assert m._window("TextEdit")["window_id"] == 11
    monkeypatch.setitem(m.WANT, "title", "does-not-exist")
    with pytest.raises(SystemExit, match="no TextEdit window whose title"):
        m._window("TextEdit")  # must NOT silently use another window


def test_window_id_selector_and_ambiguous_title(monkeypatch):
    m = load()
    _with_windows(m, monkeypatch)
    monkeypatch.setitem(m.WANT, "window", "11")
    assert m._window("X")["window_id"] == 11
    monkeypatch.setitem(m.WANT, "window", "99")
    with pytest.raises(SystemExit, match="no window 99"):
        m._window("X")
    monkeypatch.setitem(m.WANT, "window", None)
    monkeypatch.setitem(m.WANT, "title", "c")  # matches both titles
    with pytest.raises(SystemExit, match="2 X windows match"):
        m._window("X")


def test_selectors_are_stripped_from_argv_before_dispatch():
    m = load()
    out = m._pop_selectors(["TextEdit", "click:button:OK", "--title", "scratch", "--fg"])
    assert out == ["TextEdit", "click:button:OK", "--fg"] and m.WANT["title"] == "scratch"
    m.WANT["title"] = None
    with pytest.raises(SystemExit, match="numeric"):
        m._pop_selectors(["--window", "abc"])
    m.WANT["window"] = None


def test_do_acts_on_the_pinned_window_not_the_app_name(monkeypatch):
    m = load()
    seen = {}
    monkeypatch.setattr(m, "_window", lambda app, strict=False: {"pid": 7, "window_id": 11})

    def fake(tool, args=None, timeout=90):
        seen[tool] = args
        return {"ok": True, "steps": []}

    monkeypatch.setattr(m, "call", fake)
    m.cmd_do(["TextEdit", "click:button:OK"])
    assert (
        seen["run_steps"]["pid"] == 7
        and seen["run_steps"]["window_id"] == 11
        and "app" not in seen["run_steps"]
    )


def test_bench_never_touches_an_already_running_app(monkeypatch):
    import importlib.util as u

    spec = u.spec_from_file_location("breadth", PATH.parent.parent / "bench" / "breadth.py")
    assert spec and spec.loader
    b = u.module_from_spec(spec)
    spec.loader.exec_module(b)
    monkeypatch.setattr(b, "is_running", lambda app: True)
    me = b.Meter()
    me.sh = lambda *a, **k: pytest.fail("the bench ran a command against a running Calculator")  # type: ignore[method-assign]
    with pytest.raises(b.Skip, match="not ours"):
        b.t_calc(me)


def test_password_row_is_masked_whatever_its_label(monkeypatch):
    m = load()
    row = {"ref": "p1:0", "role": "textbox", "name": "Create account", "states": {"password": True}}
    assert "chars" in m._shown("Create account", "hunter2", row)
    assert "chars" in m._shown(
        "x", "hunter2", {"role": "AXTextField", "subrole": "AXSecureTextField"}
    )
    assert m._shown("Create account", "hunter2", {"role": "textbox"}) == "hunter2"
    assert "hunter2" not in m._fmt_ref({**row, "value": "hunter2"})


def test_tree_markdown_is_never_trimmed_and_named_removals_survive():
    m = load()
    assert m.compact_diff(
        '+ [1] AXSheet "Error"\n- [2] AXSheet "Are you sure?"\n- [3] AXButton (x)'
    ) == ('+ [1] AXSheet "Error"\n- [2] AXSheet "Are you sure?"')


def test_do_prints_full_tree_untouched(monkeypatch, capsys):
    m = load()
    monkeypatch.setattr(m, "_window", lambda app, strict=False: {"pid": 1, "window_id": 2})
    tree = '- [1] AXButton "OK"\n- [2] AXTextField "Name"'
    monkeypatch.setattr(
        m,
        "call",
        lambda *a, **k: {
            "ok": True,
            "steps": [],
            "observation": {"state": {"tree_markdown": tree}},
        },
    )
    m.cmd_do(["App", "click:button:OK"])
    assert tree in capsys.readouterr().out


def test_menu_failure_uses_refusal_text_not_raw_json(monkeypatch, capsys):
    m = load()
    monkeypatch.setattr(m, "_window", lambda app, strict=False: {"pid": 1, "window_id": 2})
    monkeypatch.setattr(
        m,
        "call",
        lambda *a, **k: {
            "effect": "refused",
            "error": {"code": "menu_item_disabled", "hint": "Save is disabled"},
            "url": "https://x?token=S",
        },
    )
    m.cmd_do(["App", "menu:File>Save"])
    out = capsys.readouterr().out
    assert "FAIL" in out and "menu_item_disabled" in out and "token=S" not in out


def test_persist_request_rebinds_a_cached_throwaway_session(monkeypatch, tmp_path):
    m = load()
    monkeypatch.setattr(m, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(m, "WEB_STATE", tmp_path / "s.json")
    (tmp_path / "s.json").write_text(
        '{"target_id":"t","tab_id":"b","persist":false,"pid":1,"window_id":2}'
    )
    calls = []

    def fake(tool, args=None, timeout=90):
        calls.append(tool)
        if tool == "get_browser_state" and "target_id" in (args or {}):
            return {"status": "ok"}
        if tool == "browser_prepare":
            raise SystemExit("rebinding")  # reached: the cached throwaway state was NOT reused
        return {}

    monkeypatch.setattr(m, "call", fake)
    assert m.web_state(persist=False)["persist"] is False  # plain request reuses the cache
    with pytest.raises(SystemExit, match="rebinding"):
        m.web_state(persist=True)


def test_look_prints_a_full_tree_untouched(monkeypatch, capsys):
    m = load()
    monkeypatch.setattr(m, "_window", lambda app, strict=False: {"pid": 1, "window_id": 2})
    tree = '- [1] AXButton "OK"\n- [2] AXTextField "Name"'
    monkeypatch.setattr(m, "call", lambda *a, **k: {"tree_markdown": tree})
    m.cmd_look(["App"])
    assert tree in capsys.readouterr().out


def _close_setup(m, monkeypatch, tmp_path, alive_for):
    monkeypatch.setattr(m, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(m, "WEB_STATE", tmp_path / "s.json")
    (tmp_path / "s.json").write_text('{"pid": 4242}')
    monkeypatch.setattr(m, "PROFILES", tmp_path / "profiles")
    (tmp_path / "profiles" / m.profile_name()).mkdir(parents=True)
    monkeypatch.setattr(m, "call", lambda *a, **k: {})
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    left = {"n": alive_for}

    def kill(pid, sig):
        assert pid == 4242 and sig == 0
        if left["n"] <= 0:
            raise ProcessLookupError
        left["n"] -= 1

    monkeypatch.setattr(m.os, "kill", kill)


def test_close_wipe_waits_for_the_browser_to_exit_then_wipes(monkeypatch, tmp_path, capsys):
    m = load()
    _close_setup(m, monkeypatch, tmp_path, alive_for=3)
    m.cmd_web(["close", "--wipe"])
    assert not (tmp_path / "profiles" / m.profile_name()).exists()
    assert "profile wiped" in capsys.readouterr().out


def test_close_wipe_refuses_to_delete_a_profile_in_use(monkeypatch, tmp_path):
    m = load()
    _close_setup(m, monkeypatch, tmp_path, alive_for=10**6)
    with pytest.raises(SystemExit, match="NOT wiped"):
        m.cmd_web(["close", "--wipe"])
    assert (tmp_path / "profiles" / m.profile_name()).exists()
