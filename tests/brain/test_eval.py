"""TASK-217: the eval harness. Metrics against hand-computed values; the runner against the in-memory reader."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from brain.eval import __main__ as cli
from brain.eval import metrics, questions, runner
from tests.brain.mcp_fakes import FakeReader, N

FIXTURE = Path(__file__).with_name("eval_fixture.yaml")


def notes() -> list[N]:
    return [
        N("a", "Widget plan", "business/x"),
        N("c", "Pipeline notes", "business/x"),
        N("b", "Pipeline design", "business/x"),
        N("d", "secretword diary", "personal/deen"),
    ]


def test_ndcg_and_recall_match_hand_computed_values():
    grades = {"a": 1.0, "b": 1.0}
    # a at rank 1, b at rank 3: DCG = 1 + 1/log2(4) = 1.5; best = 1 + 1/log2(3)
    assert metrics.ndcg_at_k(["a", "x", "b"], grades) == pytest.approx(1.5 / (1 + 1 / math.log2(3)))
    assert metrics.ndcg_at_k(["a", "b"], grades) == 1.0
    assert metrics.ndcg_at_k(["x", "y"], grades) == 0.0
    # graded: the grade-2 note second: DCG = 1 + 2/log2(3); best = 2 + 1/log2(3)
    assert metrics.ndcg_at_k(["c", "b"], {"b": 2.0, "c": 1.0}) == pytest.approx(
        (1 + 2 / math.log2(3)) / (2 + 1 / math.log2(3))
    )
    assert metrics.recall_at_k(["a", "x"], grades) == 0.5
    late = ["x1", "x2", "x3", "x4", "x5", "x6", "x7", "x8", "a"]  # rank 9 is outside the top 8
    assert metrics.recall_at_k(late, grades) == 0.0 and metrics.ndcg_at_k(late, grades) == 0.0
    assert metrics.ndcg_at_k(["a", "a", "a"], grades) < 1.0  # repeats earn nothing
    with pytest.raises(ValueError):
        metrics.ndcg_at_k(["a"], {"a": 0.0})
    assert metrics.estimate_tokens("x" * 9) == 3


def test_bootstrap_is_paired_seeded_and_brackets_the_mean():
    a = [0.2, 0.5, 0.9, 0.4, 0.1]
    same = metrics.paired_bootstrap(a, a)
    assert same == {"mean_diff": 0.0, "ci95_low": 0.0, "ci95_high": 0.0}
    # a constant gain on every question has no spread, however different the questions are (pairs stay together)
    up = metrics.paired_bootstrap(a, [x + 0.1 for x in a])
    assert up["ci95_low"] == pytest.approx(0.1) and up["ci95_high"] == pytest.approx(0.1)
    b = [0.9, 0.4, 0.9, 0.8, 0.0]
    r = metrics.paired_bootstrap(a, b)
    assert r == metrics.paired_bootstrap(a, b) and r["ci95_low"] < r["mean_diff"] < r["ci95_high"]
    with pytest.raises(ValueError):
        metrics.paired_bootstrap([0.1], [])


def test_question_file_is_validated(tmp_path):
    qs = questions.load(FIXTURE)
    assert [q.id for q in qs] == ["f1", "f2", "f3", "f4"]
    assert qs[1].grades == {"b": 2.0, "c": 1.0} and qs[0].labelled_by == "draft"
    good = "{id: q, class: entity, query: x, relevant: [a]}"
    for bad in (
        "{id: q, class: nope, query: x}",
        "{id: q, class: entity, query: ''}",
        "{id: q, class: entity, query: x, relevant: a}",
        f"{good}, {good}",
        "{class: entity, query: x}",
    ):
        f = tmp_path / "q.yaml"
        f.write_text(f"questions: [{bad}]")
        with pytest.raises(ValueError):
            questions.load(f)


async def test_report_scores_each_question_and_marks_draft_labels(tmp_path):
    out = tmp_path / "r" / "report.json"
    args = cli.parser().parse_args(
        ["run", "--questions", str(FIXTURE), "--out", str(out), "--compare", "hybrid"]
    )
    text = await cli.run(args, FakeReader(notes()))
    report = json.loads(out.read_text())
    rows = {r["id"]: r for r in report["configs"]["v1"]["questions"]}
    assert rows["f1"]["ndcg"] == 1.0 and rows["f1"]["tokens"] > 0
    assert rows["f2"]["recall"] == 1.0 and rows["f2"]["ndcg"] < 1.0  # grade 1 came before grade 2
    assert report["skipped_no_labels"] == ["f4"] and report["labels"].startswith("DRAFT")
    assert report["comparison"]["mean_diff"] == 0.0
    assert text == out.with_suffix(".txt").read_text()
    assert "DRAFT" in text and "embeddings are off" in text


async def test_report_carries_no_note_or_query_text_and_domains_limit_the_view(tmp_path):
    qs = questions.load(FIXTURE)
    reader = FakeReader(notes())
    everything = await runner.evaluate(reader, runner.caller(), qs, "v1")
    dumped = json.dumps(everything)
    for secret in ("secretword", "diary", "Widget", "pipeline", "personal/deen", '"d"'):
        assert secret not in dumped
    # a caller without the restricted grant cannot reach the note, and the score says so
    limited = await runner.evaluate(reader, runner.caller(["business", "personal"]), qs, "v1")
    rows = {r["id"]: r for r in limited["configs"]["v1"]["questions"]}
    assert rows["f3"]["results"] == 0 and rows["f3"]["recall"] == 0.0
    assert {r["id"]: r for r in everything["configs"]["v1"]["questions"]}["f3"]["recall"] == 1.0
