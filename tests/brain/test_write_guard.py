"""TASK-245: the guards every Brain write passes with BRAIN_WRITE_GUARDS=1: the four librarian failures, secrets, hidden
characters; and with the flag off every one of those writes goes through as before. Fake Drive, no Google calls."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from brain import doctor, usage, write_guard
from brain.jarvis_memory import JarvisRefused
from brain.mcp.config import BrainMcpSettings
from brain.write_mcp import DOC_MIME, TEXT_CAP, Writer, WriteRefused
from tests.brain.test_jarvis_memory import rig  # noqa: F401
from tests.brain.test_write_mcp import DOC, MD, ROOT, FakeWriteDrive, mt

BODY = "\n\n".join(
    f"Paragraph {n}: the quick brown fox keeps note number {n} about the build." for n in range(20)
)
NOTE = f"---\ntype: note\ntitle: Build log\ntags: [a, b]\n---\n\n# Build log\n\n{BODY}\n"
# built at run time so no secret-shaped literal sits in the repository
KEY = "AKIA" + "Q" * 16


def writer(tmp_path, guards: bool, text: str = NOTE) -> tuple[FakeWriteDrive, Writer]:
    d = FakeWriteDrive()
    d.text[MD] = text
    return d, Writer(d, root_id=ROOT, log_path=str(tmp_path / "w.log"), guards=guards)


def unquoted_colon(d, w):
    return w.edit_note(MD, "title: Build log", "title: Build log: the night", mt(d, MD))


def dropped_suffix(d, w):
    return w.rename_note(MD, "a")


def truncated_read(d, w):
    d.text[MD] = NOTE + "\nfiller line\n" * 6000  # longer than note_info returns
    assert w.note_info(MD)["text_truncated"]
    return w.update_note(MD, w.note_info(MD)["text"], mt(d, MD))


def whole_rewrite(d, w):
    fresh = "\n\n".join(
        f"Entirely different sentence {n} replacing what was there before." for n in range(20)
    )
    return w.edit_note(MD, BODY, fresh, mt(d, MD))


FOUR = [
    (unquoted_colon, "would not parse"),
    (dropped_suffix, "keeps the .md"),
    (truncated_read, "cut copy"),
    (whole_rewrite, "use a proposal"),
]


@pytest.mark.parametrize("case,words", FOUR, ids=[c.__name__ for c, _ in FOUR])
def test_each_librarian_failure_is_refused_with_the_guards_on_and_unchanged_with_them_off(
    tmp_path, case, words
):
    d, w = writer(tmp_path, True)
    with pytest.raises(WriteRefused, match=words):
        case(d, w)
    assert not [c for c in d.calls if c[0] in ("update", "rename")]
    d, w = writer(tmp_path, False)
    case(d, w)
    assert len(d.calls) == 1


def test_a_normal_edit_frontmatter_change_and_append_pass(tmp_path):
    d, w = writer(tmp_path, True)
    w.edit_note(MD, "note number 3 about", "note number three about", mt(d, MD))
    w.set_frontmatter(MD, {"summary": "Build: what happened", "tags": ["x"]}, mt(d, MD))
    w.update_note(MD, d.text[MD] + "\n## Later\n\nOne more line.\n", mt(d, MD))
    w.rename_note(MD, "build-log.MD")
    assert [c[0] for c in d.calls] == ["update", "update", "update", "rename"]


def test_a_secret_is_refused_without_repeating_it_but_an_old_one_does_not_block_other_edits(
    tmp_path,
):
    d, w = writer(tmp_path, True)
    for text in (
        f"key is {KEY}",
        "-----BEGIN RSA " + "PRIVATE KEY-----",
        "password: " + "hunter2hunter2",
        "Authorization: Bearer " + "abc123" * 5,
        "token ahk_" + "z" * 43,
        "sk-ant-" + "a" * 40,
        "ghp_" + "a" * 36,
        "xoxb-" + "1" * 20,
    ):
        with pytest.raises(WriteRefused) as no:
            w.edit_note(MD, "# Build log", f"# Build log\n\n{text}", mt(d, MD))
        assert "secret" in str(no.value) and text.split()[-1] not in str(no.value), text[:6]
    with pytest.raises(WriteRefused, match="secrets never"):
        w.set_frontmatter(MD, {"summary": KEY}, mt(d, MD))
    with pytest.raises(WriteRefused, match="secrets never"):
        w.rename_note(MD, f"{KEY}.md")
    assert d.calls == []
    d, w = writer(tmp_path, True, NOTE + f"\nold: {KEY}\n")
    w.edit_note(MD, "note number 3 about", "note number three about", mt(d, MD))
    for prose in (
        "The password: stored in Keychain, not here.",
        "A bearer token is sent in the header.",
        "password: ********",
    ):
        assert write_guard.scan(prose) is None, prose


@pytest.mark.parametrize("ch", ["\u200b", "\u200d", "\u202e", "\u2066", "\u3164", "\ufeff"])
def test_zero_width_and_bidi_characters_are_refused(tmp_path, ch):
    d, w = writer(tmp_path, True)
    with pytest.raises(WriteRefused, match="zero-width|bidi"):
        w.edit_note(MD, "# Build log", f"# Build{ch} log", mt(d, MD))
    assert d.calls == [] and write_guard.scan("\ufeff# a file that starts with a BOM") is None


def test_the_header_may_not_be_lost_or_change_shape():
    for new in (
        NOTE.split("---\n", 2)[2],
        NOTE.replace("title: Build log", "title:\n  a: b"),
        NOTE.replace("tags: [a, b]", "tags: {a: b}"),
    ):
        found = write_guard.check(NOTE, new)
        assert found and found[0] == "frontmatter", new[:40]
    assert write_guard.check(NOTE, NOTE.replace("tags: [a, b]", "tags: a")) is None
    assert (
        write_guard.check("---\n\na rule, not a header\n", "---\n\na rule, not a header!\n") is None
    )


def test_a_google_doc_header_is_checked_as_the_indexer_reads_it():
    old = "type: note\ntitle: Plan\n\nBody text."
    found = write_guard.check(old, old.replace("title: Plan", "title: Plan: phase two"), doc=True)
    assert found and found[0] == "frontmatter"
    assert write_guard.check(old, old.replace("Body text.", "Body text, longer."), doc=True) is None
    d = FakeWriteDrive()
    d.text[DOC] = old
    w = Writer(d, root_id=ROOT, log_path="/dev/null", guards=True)
    with pytest.raises(WriteRefused, match="would not parse"):
        w.update_note(DOC, "---\ntitle: a: b\n---\n\nBody text.", mt(d, DOC))
    assert d.files[DOC]["mimeType"] == DOC_MIME and d.calls == []


def test_the_text_cap_matches_what_note_info_returns():
    long = "x " * TEXT_CAP
    assert write_guard.check_whole_replace(long, "short", TEXT_CAP)
    assert write_guard.check_whole_replace(long, long + "more", TEXT_CAP) is None


def test_the_flag_is_off_unless_set(monkeypatch, tmp_path):
    monkeypatch.delenv("BRAIN_WRITE_GUARDS", raising=False)
    assert Writer(FakeWriteDrive(), log_path=str(tmp_path / "l")).guards is False
    monkeypatch.setenv("BRAIN_WRITE_GUARDS", "1")
    assert Writer(FakeWriteDrive(), log_path=str(tmp_path / "l")).guards is True


def test_jarvis_create_and_update_go_through_the_same_guard(rig):  # noqa: F811
    drive, _, jm, _ = rig
    jm.guards = True
    parent = jm.root
    for name, text in (
        ("n.md", f"key {KEY}"),
        ("n\u202e.md", "fine"),
        ("n.md", "---\na: b: c\n---\n"),
    ):
        with pytest.raises(JarvisRefused):
            jm.create_note(parent, name, text)
    note = jm.create_note(parent, "n.md", NOTE)
    with pytest.raises(JarvisRefused, match="proposal|cut copy"):
        jm.update(note["id"], "---\ntype: note\n---\n\ngone\n")
    assert KEY not in "".join(drive.text.values())
    jm.guards = False
    jm.create_note(parent, "off.md", f"key {KEY}")


def test_refusals_are_counted_by_reason_for_doctor_without_any_note_text(monkeypatch, tmp_path):
    db = tmp_path / "usage.db"
    monkeypatch.setattr(
        "brain.mcp.config.BrainMcpSettings",
        lambda: SimpleNamespace(usage_log=True, usage_db=str(db)),
    )
    d, w = writer(tmp_path, True)
    for _ in range(2):
        with pytest.raises(WriteRefused):
            w.edit_note(MD, "# Build log", f"# Build log {KEY}", mt(d, MD))
    with pytest.raises(WriteRefused):
        w.rename_note(MD, "a")
    got = doctor.report(str(db))
    assert got["write_refusals"] == {"name": 1, "secret": 2}
    assert "writes refused by the guards: name 1, secret 2" in doctor.table(got)
    log = usage.UsageLog(str(db))
    rows = log.db.execute("SELECT * FROM refusals").fetchall()
    log.close()
    assert KEY not in json.dumps(rows) and "Build" not in json.dumps(rows)
    assert BrainMcpSettings.model_fields["usage_log"].default is False


@pytest.mark.parametrize(
    "ch",
    [
        "\u00ad",
        "\u2060",
        "\u2063",
        "\u2028",
        "\u115f",
        "\uffa0",
        "\U000e0041",
        "\U000e0000",
    ],
    ids=lambda c: f"U+{ord(c):04X}",
)
def test_every_hidden_character_is_refused_and_the_name_rules_use_the_same_set(ch):
    from hub.agents.label import plain, skeleton
    from hub.invisible import is_invisible

    assert is_invisible(ch)
    found = write_guard.scan(f"pay{ch}ment", "payment")
    assert found and found[0] == "invisible_chars"
    assert write_guard.scan(f"pay{ch}ment", f"pay{ch}ment") is None  # already there: not held back
    assert ch not in plain(f"Jar{ch}vis") and skeleton(f"Jar{ch}vis") == skeleton("Jarvis")


def test_drawn_arabic_signs_are_ordinary_text():
    assert write_guard.scan("ayah \u06dd and number \u0600 \u0661") is None


def test_a_json_style_password_is_a_secret():
    for text in ('{"password": "hunter2hunter2"}', "{'pwd': 'two words here'}"):
        found = write_guard.scan(text)
        assert (
            found
            and found[0] == "secret"
            and "hunter2" not in found[1]
            and "two words" not in found[1]
        ), text
    for fine in (
        '{"password": "********"}',
        '{"password": "${PASSWORD}"}',
        '"password": null',
        'the "password" field',
    ):
        assert write_guard.scan(fine) is None, fine


def test_a_body_fix_passes_on_an_already_broken_header_only_when_the_header_is_left_alone():
    broken = "---\ntype: note\nsummary: a: b\n---\n\nsome body\n"
    assert write_guard.check(broken, broken.replace("some body", "some better body")) is None
    still = write_guard.check(broken, broken.replace("type: note", "type: log"))
    assert still and still[0] == "frontmatter"
    good = "---\ntype: note\n---\n\nsome body\n"
    now_bad = write_guard.check(good, good.replace("type: note", "type: a: b"))
    assert now_bad and now_bad[0] == "frontmatter"


# real words: Persian "mi-ravam" and "khub-surat", Urdu mixed with a number
ZWNJ_TEXT = "\u0645\u06cc\u200c\u0631\u0648\u0645 \u062e\u0648\u0628\u200c\u0635\u0648\u0631\u062a"
RLM_TEXT = "Order \u200f\u0642\u06cc\u0645\u062a 250\u200f rupees, \u200eABC\u200e, \u061c12"


def test_urdu_and_persian_typing_is_not_hidden_text_but_names_stay_strict():
    from hub.agents.label import plain

    assert write_guard.scan(ZWNJ_TEXT) is None and write_guard.scan(RLM_TEXT) is None
    assert write_guard.scan("\u0645\u06cc\u200d\u0631") is None
    for bad in (
        "pay\u200cment",  # a joiner between Latin letters
        "\u0645\u200c abc",  # Arabic on one side only
        "\u200c\u0645",
        "\u0645\u200c\u200c\u0631",
        "\u0645\u202e\u0631",  # an override is never ordinary
        "\u2067\u0645\u2069",
    ):
        found = write_guard.scan(bad)
        assert found and found[0] == "invisible_chars", ascii(bad)
    for name in (ZWNJ_TEXT + ".md", "a\u200f.md"):
        found = write_guard.check_name("a.md", name)
        assert found and found[0] == "invisible_chars", ascii(name)
    assert "\u200c" not in plain(ZWNJ_TEXT) and "\u200f" not in plain(RLM_TEXT)


@pytest.mark.parametrize("mark", ["\u200e", "\u200f", "\u061c", "\u200c", "\u200d"])
def test_a_mark_or_joiner_allowed_in_prose_cannot_split_a_secret(mark):
    # the joiners are only allowed between Arabic letters, so put Arabic around them as well as the plain split
    for split in (
        KEY[:6] + mark + KEY[6:],
        "ghp_" + "a" * 10 + mark + "a" * 26,
        f"pass\u0628{mark}\u0628 {KEY[:6]}{mark}{KEY[6:]}",
    ):
        found = write_guard.check("body\n", f"body\n{split}\n")
        assert found and found[0] == "secret", split.encode("unicode_escape")


# a family (man ZWJ woman ZWJ girl), a rainbow flag (selector before the joiner), a woman technologist (skin tone before it)
EMOJI = (
    "\U0001f468\u200d\U0001f469\u200d\U0001f467",
    "\U0001f3f3\ufe0f\u200d\U0001f308",
    "\U0001f469\U0001f3fd\u200d\U0001f4bb",
    "\U0001f3c3\u200d\u2640\ufe0f",
)


def test_a_joiner_inside_an_emoji_sequence_is_ordinary_in_text_and_never_in_a_name():
    for emoji in EMOJI:
        assert write_guard.scan(f"party {emoji} tonight") is None, ascii(emoji)
        found = write_guard.check_name("a.md", f"a{emoji}.md")
        assert found and found[0] == "invisible_chars", ascii(emoji)
    for bad in (
        "a\u200db",
        "\U0001f468\u200db",
        "a\u200d\U0001f469",
        "\U0001f468\u200c\U0001f469",  # ZWNJ is not part of emoji
        "\U0001f468\u200d\u200d\U0001f469",
        "\ufe0f\u200d\U0001f469",  # a selector with no emoji before it
    ):
        found = write_guard.scan(bad)
        assert found and found[0] == "invisible_chars", ascii(bad)
