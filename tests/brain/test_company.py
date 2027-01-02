"""Item 30: only a Business note that Ayman marked, with nothing private about it, is ever offered, and only as a pointer."""

from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from brain import cli, company

NOTE = {"drive_id": "d1", "title": "Pricing for the launch", "type": "decision", "domain": "business/yuen-ai",
        "tags": ["company", "pricing"], "summary": "Three tiers, decided in December.", "modified_time": "2026-12-20T10:00:00Z"}  # fmt: skip


def yes(note):
    """What he answered, had he been shown this note as it is and said offer."""
    return {str(note["drive_id"]): {"answer": "offer", "stamp": company.stamp(note)}}


def test_a_marked_business_note_he_said_yes_to_is_offered_as_a_pointer_only():
    assert company.pointers([NOTE], yes(NOTE)) == [
        {
            "drive_id": "d1",
            "title": "Pricing for the launch",
            "type": "decision",
            "modified_time": "2026-12-20T10:00:00Z",
        }
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"domain": "personal"},
        {"domain": "businesslike/x"},
        {"domain": "personal/deen"},
        {"tags": ["pricing"]},  # not marked
        {"tags": []},
        {"title": "Salary for the first hire"},
        {"summary": "Confidential: the client's numbers."},
        {"tags": ["company", "private"]},
        {"summary": "ملاحظة"},
        {"drive_id": ""},
    ],
)
def test_even_a_yes_does_not_offer_what_is_unmarked_private_or_outside_business(change):
    assert company.pointers([NOTE | change], yes(NOTE | change)) == []


def test_the_command_is_off_unless_switched_on(monkeypatch):
    monkeypatch.delenv("BRAIN_COMPANY_LINK", raising=False)
    monkeypatch.setattr(
        cli, "load_graph", lambda s: pytest.fail("off: the graph is not even opened")
    )
    got = CliRunner().invoke(cli.app, ["company-pointers"])
    assert got.exit_code != 0 and "off" in got.output


# the prover's cases (PROOF.md, item 30), in made-up words: each is marked for the company and must stay here
@pytest.mark.parametrize(
    "change",
    [
        {"title": "Bank details of the Zorp client"},
        {"summary": "Their IBAN and sort code for the next invoice."},
        {"title": "Sick leave for March"},
        {"title": "The Zorp lawsuit: next steps"},
        {"title": "Dismissal of a contractor"},
        {"summary": "Call them on +44 7700 900123."},
        {"title": "Moving dates around a family matter"},
        {"title": "DRAFT do not share"},
        {"title": "Launch plan", "tags": ["company", "do-not-share"]},
        {"summary": "Write to sam.made-up@example.com about it."},
    ],
)
def test_a_note_about_a_private_matter_is_not_offered_unasked_and_is_shown_first(change):
    note = NOTE | change
    assert company.pointers([note], {}) == []
    assert company.kept_back([note], {}) == [("d1", company.NOT_ASKED)]
    plain = NOTE | {"drive_id": "a0"}  # sorts before d1 by id: doubtful still comes first
    assert [(n["drive_id"], d) for n, d in company.to_ask([plain, note], {})] == [
        ("d1", True),
        ("a0", False),
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"status": "archived"},
        {"status": "superseded"},
        {"path": "Business/Archive/Old pricing.md"},
        {"tags": ["company", "archived"]},
    ],
)
def test_an_archived_note_is_kept_back(change):
    assert company.pointers([NOTE | change], yes(NOTE | change)) == []
    assert company.kept_back([NOTE | change], {}) == [("d1", company.ARCHIVED)]


def test_nothing_goes_without_his_yes_a_no_stays_no_and_a_changed_note_is_asked_again(tmp_path):
    path = str(tmp_path / "answers.json")
    plain = NOTE | {"summary": "Decided on 2026-12-20: three tiers, reviewed again in 2027."}
    assert company.pointers([plain], company.load_answers(path)) == []  # no file: nothing goes
    assert company.to_ask([plain], {}) == [(plain, False)]
    company.decide(path, plain, "keep")
    assert company.kept_back([plain], company.load_answers(path)) == [("d1", company.SAID_NO)]
    company.decide(path, plain, "offer")
    assert len(company.pointers([plain], company.load_answers(path))) == 1
    changed = plain | {"summary": "Now with the client's burnout in it."}  # no word list knows it
    assert company.pointers([changed], company.load_answers(path)) == []
    assert company.to_ask([changed], company.load_answers(path))[0][0] == changed


def test_a_private_note_cannot_be_said_yes_to_and_unmarked_ones_are_never_named(tmp_path):
    path = str(tmp_path / "answers.json")
    for bad in (NOTE | {"title": "Confidential numbers"}, NOTE | {"tags": []}):
        with pytest.raises(ValueError):
            company.decide(path, bad, "offer")
    assert company.kept_back([NOTE | {"tags": [], "title": "Bank details"}], {}) == []
    (tmp_path / "answers.json").write_text("not json")
    assert company.load_answers(path) == {}


def test_in_compose_his_answers_are_on_a_volume_both_services_have():

    root = Path(__file__).resolve().parents[2]
    services = yaml.safe_load((root / "compose.yaml").read_text())["services"]
    for name in ("brain-mcp", "brain-indexer"):  # who writes them, and where the command runs
        where = services[name]["environment"]["BRAIN_COMPANY_ANSWERS"]
        assert where == "/dismissals/company-answers.json"
        assert "brain-dismissals:/dismissals" in services[name]["volumes"]
