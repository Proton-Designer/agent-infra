"""What a deploy makes of the indexer's /healthz answer."""

from __future__ import annotations

import pytest

from ops.deploy_check import ended, indexer


@pytest.mark.parametrize(
    ("body", "says"),
    [
        ('{"healthy": true}', "ok"),
        ('{"healthy": false, "error_source": "ours", "seconds_since_try": 1}', "ours"),
        ('{"healthy": false, "error_source": "google", "seconds_since_try": 91}', "outside:google"),
        ('{"healthy": false, "error_source": "google", "seconds_since_try": 151}', "unknown"),
        ('{"healthy": false, "error_source": "neo4j", "seconds_since_try": null}', "unknown"),
        ('{"healthy": false, "error_source": null, "seconds_since_try": null}', "unknown"),
        ('{"healthy": false, "last_error": "AuthExpired"}', "unknown"),  # an older indexer
        ("", "unknown"),
        ("<html>", "unknown"),
        ("[]", "unknown"),
    ],
)
def test_the_word(body, says):
    assert indexer(body) == says


def test_the_ended_loops_by_name():
    body = '{"late": [{"part": "rules", "ended": false}, {"part": "mail bridge", "ended": true}, {"part": "a", "ended": true}]}'
    assert ended(body) == ["a", "mail bridge"]
    assert ended("") == ended("<html>") == ended("{}") == ended('{"late": 5}') == []
