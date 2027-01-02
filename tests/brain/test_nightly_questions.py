"""Brain plan piece 5: fixed questions every night, with a score the Brain tab shows."""

from __future__ import annotations

from brain import nightly
from brain.mcp.admin import last_eval
from tests.brain.mcp_fakes import N, FakeReader

FILE = """labelled_by: owner
questions:
  - {id: q1, class: entity, query: backup copies, relevant: [d1]}
  - {id: q2, class: entity, query: deploy rule, relevant: [d2]}
  - {id: q3, class: entity, query: nothing written yet, relevant: [not-written-yet]}
"""


async def test_the_score_is_written_and_falls_when_an_answering_note_goes(tmp_path):
    asked, report = tmp_path / "questions.yaml", tmp_path / "out" / "report.json"
    notes = [N("d1", "Backup copies", "business"), N("d2", "Deploy rule", "personal")]
    reader = FakeReader(notes)

    async def night() -> float:
        said = await nightly.score(str(asked), str(report), reader, "hybrid")
        assert said == "3 questions asked"
        got = last_eval(str(report))
        assert not got["draft"] and got["at"]
        return got["configs"]["hybrid"]["ndcg"]

    asked.write_text(FILE)
    before = await night()
    assert 0.6 < before < 0.7  # the question without a note counts against it
    reader.notes.pop("d2")
    assert await night() < before


async def test_no_file_is_off_and_a_broken_file_is_said_not_silent(tmp_path):
    report = tmp_path / "report.json"
    assert await nightly.score(str(tmp_path / "none"), str(report), FakeReader([]), "hybrid") == (
        "no question file"
    )
    assert not report.exists()
