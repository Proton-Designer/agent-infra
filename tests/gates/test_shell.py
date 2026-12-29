"""Which recorded shell commands prove a named check, and which do not (hub/gates/shell.py)."""

from __future__ import annotations

import os
import re
import subprocess
import time

import pytest

from hub.gates.evidence import ran
from hub.gates.shell import CUT, folders_in, lines_in, mentions, tokens
from tests.gates.test_fields_and_admissions import hook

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


# ---- against a real shell: the check is a stub that fails, so a command that still ends in 0 proves nothing ----------------------
FAILS = "pytest -q"
FOOLS = [
    # words that no shell runs: comments, the text of a heredoc
    "true # && pytest -q",
    "true # ; pytest -q",
    "ls # it's\n# pytest -q",
    "set -e\ncat > x.sh <<EOF\npytest -q\nEOF",
    "set -e; cat > x.sh <<'E F'\nit's\npytest -q\nE F\necho ok",
    "set -e; cat <<-A <<B\n\tpytest -q\n\tA\npytest -q\nB",
    # the status of a substitution is not the command's
    "echo `cd . && pytest -q`",
    'echo "`cd . && pytest -q`"',
    "export A=`cd . && pytest -q`",
    # an operator at the end of a line goes on in the next one
    "true ||\npytest -q",
    "pytest -q |\ncat",
    # the shell leaves with 0 whatever happens
    "trap 'exit 0' EXIT; pytest -q",
    "trap 'exit 0' ERR; pytest -q",
    "eval 'exit 0'; pytest -q",
    # another thing of that name
    "pytest() { true; }; pytest -q",
    "function pytest { true; }; pytest -q",
    "function pytest() { true; }\n(pytest -q)",
    "shopt -s expand_aliases\nalias pytest=true\npytest -q",
    # read, never run
    "set -n; pytest -q",
    "bash -c 'set -o noexec\npytest -q'",
    "bash -o noexec -c 'pytest -q'",
    "bash --version -c 'pytest -q'",
    "python3 -V -m pytest -q",
    "python3 -h -m pytest -q",
    # a setting that was not made, or was taken back
    'false && set -e; pytest -q; echo done',
    '[ -n "$NOPE" ] && set -e; pytest -q; echo done',
    'true | set -e; pytest -q; echo done',
    'set -- -e; pytest -q; echo done',
    'false && set -o pipefail; pytest -q | tail -1',
    "set -e; eval 'set +e'; pytest -q; echo done",
    'set -e; { set +e; }; pytest -q; echo done',
    'set -e; if true; then set +e; fi; pytest -q; echo done',
]  # fmt: skip
STILL = [
    "# the tests\ncd . # it's here\npytest -q # all",
    "cat > x.sh <<'EOF'\nit's `odd\nEOF\npytest -q",
    'git() { true; }; git commit -m "$(cat <<\'EOF\'\na "word" # b\nEOF\n)" && pytest -q',
    "true &&\npytest -q",
    "echo `date` && pytest -q",
    "trap 'rm -f x' EXIT; pytest -q",
    "helper() { true; }; helper; pytest -q",
    "cd . && set -o pipefail && pytest -q | tail",
    "echo $((1<<2)) && pytest -q",
    "echo $'it\\'s' && pytest -q",
    "echo a#b '#' \\# && pytest -q",
]


def _really(tmp_path, command: str, code: int) -> tuple[int, bool]:
    """(its exit status in bash, was the check started as named?)"""
    stub = tmp_path / "bin" / "pytest"
    stub.parent.mkdir(exist_ok=True)
    stub.write_text(f'#!/bin/bash\n[ "$*" = -q ] && echo ran >> "{tmp_path}/log"\nexit {code}\n')
    stub.chmod(0o755)
    done = subprocess.run(
        ["bash", "-c", command], cwd=tmp_path, capture_output=True, timeout=20,
        env={"PATH": f"{stub.parent}:{os.environ['PATH']}", "HOME": str(tmp_path)},
    )  # fmt: skip
    return done.returncode, (tmp_path / "log").exists()


@pytest.mark.parametrize("command", FOOLS)
def test_a_command_that_ends_well_though_the_check_would_fail_proves_nothing(tmp_path, command):
    assert _really(tmp_path, command, 1)[0] == 0  # this is what bash does
    assert not ran(hook().evidence_command(command), FAILS)


@pytest.mark.parametrize("command", STILL)
def test_an_honest_command_of_several_lines_still_counts(tmp_path, command):
    assert _really(tmp_path, command, 0) == (0, True)
    assert _really(tmp_path, command, 1)[0] != 0
    assert ran(hook().evidence_command(command), FAILS)


@pytest.mark.parametrize("command", [c for c in FOOLS if "# ;" not in c])
def test_a_row_of_an_older_hook_proves_no_more(command):
    """Up to 0.2.18 the hook sent comments and heredocs along, a line break as " ; "."""
    row = " ".join(re.sub(r"\n\s*", " ; ", command.replace("\\\n", " ").strip()).split())
    assert not ran(row, FAILS)


@pytest.mark.parametrize(
    ("command", "wanted", "proves"),
    [
        ("make check -i", "make check", False),
        ("make check -si", "make check", False),
        ("make check --ignore-errors", "make check", False),
        ("make check -f other.mk", "make check", False),
        ("make check -C other", "make check", False),
        ("make check SHELL=/bin/true", "make check", False),
        ("make check PYTEST=true", "make check", False),
        ("MAKEFLAGS=-n make check", "make check", False),
        ("MAKEFLAGS=ik make check", "make check", False),
        ("export MAKEFLAGS=-n; make check", "make check", False),
        ("env MAKEFLAGS=-n sh -c 'make check'", "make check", False),
        ("MAKEFLAGS=-j8 make check", "make check", True),
        ("make check -kj 4 -s --output-sync=target", "make check", True),
        ("pytest -q -h", "pytest -q", False),
        ("pytest -q -V", "pytest -q", False),
        ("pytest -q -c /dev/null", "pytest -q", False),
        ("declare -x PYTEST_ADDOPTS='-k none'; pytest -q", "pytest -q", False),
        ("uv run --help pytest -q", "pytest -q", False),
        ("timeout --help 5 pytest -q", "pytest -q", False),
        ("nice --version pytest -q", "pytest -q", False),
        ("env --help pytest -q", "pytest -q", False),
        # a masked `TOKEN=$(...)`: its end belongs to the substitution
        ("TOKEN=[redacted] && make check)", "make check", False),
        ("export TOKEN=[redacted] t) && make check", "make check", True),
        # another script of the same name
        ("hub/check.sh", "brain/check.sh", False),
        ("/r/hub/check.sh", "hub/check.sh", True),
        ("cd hub && ./check.sh", "hub/check.sh", True),
        ("hub/check.sh", "check.sh", True),
        ("/r/.venv/bin/pytest -q", "pytest -q", True),
    ],
)
def test_the_same_words_with_another_meaning(command, wanted, proves):
    assert ran(command, wanted) is proves


def test_what_a_heredoc_and_a_comment_hold_does_not_leave_the_machine():
    text = "cat > .env <<EOF\nPASS=hunter2\nEOF\npytest -q # hunter2\necho 'a # b' \"$(cat <<X\nhunter2\nX\n)\""
    assert hook().evidence_command(text) == (
        "cat > .env < heredoc ; pytest -q ; echo 'a # b' \"$(cat < heredoc ; )\""
    )
    # what a shell is fed runs somewhere: the check is still to be seen in it, though it proves nothing
    fed = hook().evidence_command("cat <<EOF | ssh mini bash\npytest -q\nEOF")
    assert mentions(fed, FAILS) and not ran(fed, FAILS)
    # what is no heredoc after all stays as it is
    for text in (
        "cat <<EOF",
        "cat <<EOF\nnever closed",
        "echo $((1<<2))",
        "a <<< b",
        'x "',
        "$(",
        "`",
        "\\",
    ):
        assert hook().evidence_command(text) == text.replace("\n", " ; ")


def test_a_long_or_odd_command_is_read_in_no_time():
    big = 400_000
    began = time.process_time()
    for text in (
        "x <<EOF " * (big // 8),
        "'" * big,
        '"$(' * (big // 3),
        "# x\n" * (big // 4),
        "cat <<A\n" * 9 + "y\n" * big,
        "\\" * big,
        "(" * big,
        "$'" * big,
        "mysql " * (big // 6),
        "echo a " * (big // 7),
    ):
        hook().evidence_command(text)
    assert (
        time.process_time() - began < 20
    )  # some 0.3 s each; a pattern that runs away takes minutes


def test_a_backslash_at_the_end_of_a_comment_hides_nothing():
    assert hook().evidence_command("echo a # note \\\nmake check") == "echo a ; make check"
    assert hook().evidence_command("pytest -q \\\n  tests/x") == "pytest -q tests/x"
