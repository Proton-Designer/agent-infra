"""NIGHT-17: a card's fields are read as people write them, by the hub's check and by hub-card alike. The shapes are the ones real
sends had; the words are made up."""

from __future__ import annotations

import pytest

from hub.gates import directive_fields
from hub_teams.assets import hub_card

ALL = {"done_when": "the lamp is green", "may_touch": "lamp/", "return_format": "two lines"}
SAME = {
    "as asked": "done_when: the lamp is green\nmay_touch: lamp/\nreturn_format: two lines",
    "spaces and capitals": "Done when: the lamp is green\nMay touch: lamp/\nReturn: two lines",
    "report": "DONE-WHEN: the lamp is green\n- may-touch: lamp/\nReport: two lines",
    "bold": "**Done when:** the lamp is green\n**May touch**: lamp/\n- **Return format:** two lines",
    "headings": "## Done when\nthe lamp\nis green\n\n## May touch\n\nlamp/\n\n### Return\ntwo lines\n## Notes\nnone",
    "a heading with a remark": "## Done when (all of it)\nthe lamp is green\n# May_touch:\nlamp/\n**Report**\ntwo lines",
    "nothing after the colon": "Done when:\n  the lamp is green\nMay touch:\n  lamp/\nReturn:\n  two lines\n\nMore.",
}
PROSE = (
    "We are done when the light is green.",
    "- report the sha\n- may touch nothing without asking\n## Reporting\nweekly",
    "Tell me in your report: whether it works.",
    "## Done when\n\n## Not in scope\nthe roof",
    "done_when:\n# next",
    "done_when:\nmay_touch is the roof",
)


@pytest.mark.parametrize("read", [directive_fields.fields_in, hub_card.fields_in])
def test_each_way_of_writing_them_is_read(read):
    for name, text in SAME.items():
        assert read(text) == ALL, name


@pytest.mark.parametrize("read", [directive_fields.fields_in, hub_card.fields_in])
def test_prose_and_empty_headings_are_not_fields(read):
    for text in PROSE:
        assert read(text) == {}, text


@pytest.mark.parametrize("read", [directive_fields.fields_in, hub_card.fields_in])
def test_two_on_one_line_and_return_before_report(read):
    said = read(
        "Some work. done_when: the lamp is green. may_touch: lamp/; return_format: two lines"
    )
    assert said == ALL | {"done_when": "the lamp is green.", "may_touch": "lamp/;"}
    assert read("Report: what broke\nReturn: two lines")["return_format"] == "two lines"


def test_the_check_and_the_card_agree(tmp_path):
    spec = tmp_path / "spec.md"
    spec.write_text("## Done when\nthe lamp is green\n\nMay touch: lamp/\n")
    assert hub_card.spec_fields(str(spec), {"return_format": "given"}) == ALL | {"return_format": "given"}  # fmt: skip
    assert directive_fields.missing(spec.read_text()) == ["return_format"]
    assert directive_fields.missing(directive_fields.compose("x", "", "")) == ["may_touch", "return_format"]  # fmt: skip
    assert directive_fields.missing("Details.\n\nDone when: it rings") == [
        "may_touch",
        "return_format",
    ]  # the New task form
