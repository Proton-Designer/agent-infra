"""Which recorded shell commands prove a named check, and which do not (hub/gates/shell.py)."""

from __future__ import annotations

import pytest

from hub.gates.evidence import ran
from hub.gates.shell import CUT, folders_in, lines_in, mentions, tokens

WANT = "pytest -q tests/x"
# it ran, whole, and the command's exit status is its own
RAN = [
    'uv run --frozen pytest -q tests/x',
    'uv run --with foo pytest -q tests/x',
    'uv run --with=foo -q pytest -q tests/x',
    'uv run --directory /w pytest -q tests/x',
    'uv --directory /w run pytest -q tests/x',
    'uv run --project /w pytest -q tests/x',
    'uv run -m pytest -q tests/x',
    "sh -c 'pytest -q tests/x'",
    "sh -ec 'pytest -q tests/x'",
    "bash -euo pipefail -c 'pytest -q tests/x'",
    "bash -euo pipefail -c 'pytest -q tests/x | tail'",
    "bash -o pipefail -lc 'pytest -q tests/x | tee log'",
    "dash -c 'pytest -q tests/x'",
    '(pytest -q tests/x)',
    '( cd /w && pytest -q tests/x )',
    '{ pytest -q tests/x; }',
    '{ cd /w; pytest -q tests/x; } > log 2>&1',
    'set -o pipefail; pytest -q tests/x | tail -5',
    'set -euo pipefail ; cd /w ; pytest -q tests/x ; echo done',
    'timeout -k 5 60 pytest -q tests/x',
    'timeout --signal=KILL 60 pytest -q tests/x',
    'nice -10 pytest -q tests/x',
    'caffeinate -i pytest -q tests/x',
    'agent-job test --urgent -- pytest -q tests/x',
    'agent-job test --urgent --what x -- pytest -q tests/x',
    "agent-job test --what 'a ; b' --urgent -- pytest -q tests/x",
    'AGENT_JOBS_URGENT=1 agent-job test -- pytest -q tests/x',
    "/r/.agent-team/bin/agent-job test -- bash -lc 'cd /w && uv run pytest -q tests/x'",
    'cd /w || exit 1; pytest -q tests/x',
    'pytest -q tests/x && git status # done',
    "PYTEST_ADDOPTS='-p no:cacheprovider -q' pytest -q tests/x",
    'export PYTEST_ADDOPTS=-q ; pytest -q tests/x',
    'pytest -q tests/x -n 4',
    "pytest -q tests/x -x --maxfail=2 && echo 'a;b'",
    'env -u PYTEST_ADDOPTS pytest -q tests/x',
    'python3 -X dev -m pytest -q tests/x',
    'cd "/w dir" && pytest -q tests/x',
    'echo hi | pytest -q tests/x',
    'test -d x || mkdir x; pytest -q tests/x',
]  # fmt: skip
# it did not run, or not whole, or its failure would not show
NOT = [
    'pytest -q tests/x -k one',
    'pytest -q tests/x -kone',
    'pytest -q tests/x -qk one',
    'pytest -q tests/x --lf',
    'pytest -q tests/x --deselect tests/x/a.py',
    'pytest -q tests/x --deselect=tests/x/a.py',
    "pytest -q tests/x -m 'not slow'",
    'PYTEST_ADDOPTS=--collect-only pytest -q tests/x',
    "PYTEST_ADDOPTS='-k a' agent-job test -- pytest -q tests/x",
    'export PYTEST_ADDOPTS=--lf ; pytest -q tests/x',
    "env PYTEST_ADDOPTS=--lf sh -c 'pytest -q tests/x'",
    "export PYTEST_ADDOPTS='-k x' && bash -c 'pytest -q tests/x'",
    "bash -ec 'pytest -q tests/x && echo; echo'",
    "bash -c 'pytest -q tests/x; echo'",
    "bash -nc 'pytest -q tests/x'",
    '(pytest -q tests/x; echo)',
    '(set -e; pytest -q tests/x; echo) && true',
    '(pytest -q tests/x) | tail',
    '{ pytest -q tests/x || true; }',
    'echo $(pytest -q tests/x)',
    'x=$(pytest -q tests/x)',
    'exit 0; pytest -q tests/x',
    'if [ -f a ]; then exit 0; fi; pytest -q tests/x',
    'exec true; pytest -q tests/x',
    'command -v pytest -q tests/x',
    'agent-job status pytest -q tests/x',
    "echo 'x && pytest -q tests/x'",
    'echo a \\&\\& pytest -q tests/x',
    'set -e; if false; then a; pytest -q tests/x; fi',
    'set -e; f() { a; pytest -q tests/x; }',
    "ssh mini 'pytest -q tests/x'",
    'true || (pytest -q tests/x)',
    'false || echo | pytest -q tests/x',
    'set +o pipefail; pytest -q tests/x | tail',
    'echo pipefail; pytest -q tests/x | tail',
    'uv run --directory /w echo pytest -q tests/x',
    'pytest -q tests/x -o addopts=-k',
    '(pytest -q tests/x',
    '{ exit 0; }; pytest -q tests/x',
]  # fmt: skip


@pytest.mark.parametrize("command", RAN)
def test_a_run_with_its_own_exit_counts(command):
    assert ran(command, WANT)


@pytest.mark.parametrize("command", NOT)
def test_a_hidden_narrowed_or_skipped_run_proves_nothing(command):
    assert not ran(command, WANT)


@pytest.mark.parametrize(
    ("command", "wanted", "proves"),
    [
        ("pytest -q tests/a.py", "pytest -q", False),  # one file is not the suite
        ("pytest -q", "pytest -q", True),
        (
            "pytest tests/x -q",
            "pytest -q tests/x",
            True,
        ),  # the order of flags and paths says nothing
        ("pytest -q ./tests/x -x", "pytest tests/x -q", True),
        ("pytest -q --ignore tests/x", "pytest tests/x -q", False),
        ("pytest -q -p x tests/y", "pytest -p tests/y", False),
        ("ruff check hub", "ruff check", False),
        ("ruff check .", "ruff check", True),
        ("ruff check . --exit-zero", "ruff check .", False),
        ("make check -k", "make check", True),  # for make: keep going
        ("make check TESTS=a", "make check", False),
        ("make check V=1", "make check", True),
        ("PYTEST_ADDOPTS=--lf make check", "make check", False),
        ("export PYTEST_ADDOPTS=--lf ; make lint && make test", "make lint && make test", False),
        ("set -e ; make lint && make test", "make lint && make test", True),
        ("agent-job test -- sh -c 'make lint && make test'", "make lint && make test", True),
        ("uv run --directory /w pytest", "uv run pytest", True),
        # a narrowed run proves the same narrowed run
        ("pytest -q tests/x -k one", "pytest -q tests/x -k one", True),
        ("pytest -q --lf", "pytest -q --lf", True),
        ("set -o pipefail; pytest tests/x | tail", "set -o pipefail; pytest tests/x | tail", True),
        ("pytest -q " + CUT, "pytest -q", False),
    ],
)
def test_a_check_is_proved_by_a_run_at_least_as_wide(command, wanted, proves):
    assert ran(command, wanted) is proves


@pytest.mark.parametrize("text", ["", "'", '"a', "(", ")", "( a", "{ a", "a &&", "&& a", ";;", "a | | b", "$(", "`", "<", "a >"])  # fmt: skip
def test_text_that_is_no_command_is_read_without_an_error(text):
    assert not ran(text, WANT) and not ran(WANT, text or "x")
    assert isinstance(lines_in(text) + folders_in(text) + tokens(text), list)


def test_a_run_that_proves_nothing_is_still_seen():
    for command in ("ssh mini 'cd /w && pytest -q ./tests/x'", "eval 'pytest tests/x -q'"):
        assert not ran(command, WANT) and mentions(command, WANT)
    assert not mentions("pytest -q tests/y", WANT)


def test_the_commands_and_folders_inside_a_wrapped_one():
    command = "agent-job test --urgent -- bash -ec 'cd /w; (uv run --directory /v pytest -q a) && ruff check hub' > o 2>&1"
    assert lines_in(command) == ["cd /w", "pytest -q a", "ruff check hub"]
    assert folders_in(command) == ["/w", "/v"]
