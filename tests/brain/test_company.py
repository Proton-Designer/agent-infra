"""Item 30: only a Business note that Ayman marked, with nothing private about it, is ever offered, and only as a pointer."""

import pytest
from typer.testing import CliRunner

from brain import cli, company

NOTE = {"drive_id": "d1", "title": "Pricing for the launch", "type": "decision", "domain": "business/yuen-ai",
        "tags": ["company", "pricing"], "summary": "Three tiers, decided in December.", "modified_time": "2026-12-20T10:00:00Z"}  # fmt: skip


def test_a_marked_business_note_is_offered_as_a_pointer_only():
    assert company.pointers([NOTE]) == [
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
def test_any_doubt_keeps_a_note_out(change):
    assert company.pointers([NOTE | change]) == []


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
def test_a_marked_note_about_a_private_matter_is_kept_back_and_says_why(change):
    note = NOTE | change
    assert company.pointers([note]) == []
    assert company.kept_back([note]) == [("d1", company.PRIVATE_MATTER)]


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
    assert company.pointers([NOTE | change]) == []
    assert company.kept_back([NOTE | change]) == [("d1", company.ARCHIVED)]


def test_ordinary_business_words_and_dates_still_go_and_unmarked_notes_are_never_named():
    plain = NOTE | {"summary": "Decided on 2026-12-20: three tiers, reviewed again in 2027."}
    assert len(company.pointers([plain])) == 1 and company.kept_back([plain]) == []
    assert company.kept_back([NOTE | {"tags": [], "title": "Bank details"}]) == []
