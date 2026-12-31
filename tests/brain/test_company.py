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
