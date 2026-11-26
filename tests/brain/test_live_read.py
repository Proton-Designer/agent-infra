"""W2-4b: the live read benchmark reports numbers only, skips restricted notes and runs every mode."""

from __future__ import annotations

import json

from brain.eval import live_read
from tests.brain.mcp_fakes import FakeReader, FakeSource, N


async def test_it_reports_numbers_only_and_never_reads_a_restricted_note():
    notes = [
        N("n1", "SecretTitle", "business/x"),
        N("n2", "Other", "personal/deen"),
        N("n3", "Third", "business/x"),
    ]
    reader = FakeReader(notes)
    source = FakeSource(
        {"n1": "# SecretHeading\n\nSECRETBODY\n", "n2": "# D\n\ndeen\n", "n3": "no heading\n"}
    )
    report = await live_read.measure(reader, source, repeat=2)
    assert report["notes"] == 2 and report["with_a_heading"] == 1
    assert set(report["modes"]) == {
        "v1 full",
        "preview",
        "section",
        "full page",
        "Drive fetch alone",
    }
    assert report["modes"]["v1 full"]["samples"] == 4 and report["modes"]["section"]["samples"] == 2
    said = json.dumps(report) + live_read.table(report)
    for secret in ("Secret", "SECRET", "deen", "n1", "n3", "business"):
        assert secret not in said
