"""PIPELINE-DERIVE step 3: send-to-agent.sh types no task without its card (a fake tmux and a fake hub-card)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "overnight" / "send-to-agent.sh"


def run(
    tmp_path: Path, *args: str, card_exit: int = 0
) -> tuple[subprocess.CompletedProcess[str], str, str]:
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    fakes = {
        # an empty input box; the guarded send is one `set-buffer -b N -- TEXT ; if-shell ...` call
        "tmux": 'case "$1 $*" in *window_name*|*"#W"*) echo eng2 ;; capture-pane*) printf "❯ \\n  bypass permissions on\\n" ;;'
        f' set-buffer*) printf "%s\\n" "$5" >> {tmp_path}/typed; echo sent ;; esac',
        "hub-card": f'printf "%s\\n" "$*" >> {tmp_path}/asked; echo 01CARD; exit {card_exit}',
        "sleep": ":",
    }
    for name, body in fakes.items():
        (bin_ / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
        (bin_ / name).chmod(0o755)
    env = {
        "PATH": f"{bin_}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "SD": str(tmp_path / "sd"),
        "SEND_WAIT_S": "0",
    }
    done = subprocess.run(
        ["bash", str(SCRIPT), "team:eng2", *args], env=env, cwd=tmp_path,
        capture_output=True, text=True, timeout=60,
    )  # fmt: skip

    def read(name: str) -> str:
        path = tmp_path / name
        return path.read_text() if path.exists() else ""

    return done, read("typed"), read("asked")


def test_a_message_without_a_card_choice_is_refused(tmp_path):
    for args in (["do the thing"], ["--card", "01A", "--no-card", "do the thing"]):
        done, typed, asked = run(tmp_path, *args)
        assert done.returncode == 5 and "REFUSED" in done.stderr, done
        assert typed == "" and asked == ""


def test_a_card_is_recorded_first_and_named_in_the_message(tmp_path):
    done, typed, asked = run(tmp_path, "--card", "01CARD", "do the thing")
    assert done.returncode == 0, done.stderr
    assert typed == "do the thing (card 01CARD)\n" and asked == "sent eng2 --card 01CARD\n"


def test_new_makes_a_card_from_the_spec_file(tmp_path):
    spec = tmp_path / "spec.md"
    spec.write_text("do it")
    done, typed, asked = run(tmp_path, "--new", "Fix it", f"@{spec}")
    assert done.returncode == 0 and "CARD 01CARD" in done.stdout, done.stderr
    assert asked == f"sent eng2 --new Fix it --spec {spec}\n"
    assert str(spec) in typed and typed.endswith("(card 01CARD)\n")


def test_chat_that_is_no_task_asks_the_hub_nothing(tmp_path):
    done, typed, asked = run(tmp_path, "--no-card", "yes, go on")
    assert done.returncode == 0 and typed == "yes, go on\n" and asked == ""


@pytest.mark.parametrize(("code", "goes"), [(1, False), (2, True), (4, True)])
def test_a_refused_card_sends_nothing_but_an_unreachable_hub_never_holds_a_message(
    tmp_path, code, goes
):
    done, typed, _ = run(tmp_path, "--card", "01CARD", "do the thing", card_exit=code)
    assert (done.returncode == 0) is goes, done.stderr
    assert typed == ("do the thing (card 01CARD)\n" if goes else "")


def test_a_spec_named_for_a_new_card_is_the_one_the_card_gets(tmp_path):
    (tmp_path / "spec.md").write_text("done_when: it works")
    done, typed, asked = run(tmp_path, "--new", "Fix it", "--spec", "spec.md", "do the thing")
    assert done.returncode == 0, done.stderr
    assert asked == f"sent eng2 --new Fix it --spec {tmp_path.resolve()}/spec.md\n"
    assert typed == "do the thing (card 01CARD)\n"


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (["--new", "Fix it", "--spec", "nowhere.md", "go"], 2),
        (["--card", "01A", "--spec", "spec.md", "go"], 5),
    ],
)
def test_a_spec_that_cannot_be_used_sends_nothing(tmp_path, args, code):
    (tmp_path / "spec.md").write_text("x")
    done, typed, asked = run(tmp_path, *args)
    assert done.returncode == code and typed == "" and asked == "", done


def test_a_review_request_is_recorded_as_one(tmp_path):
    done, typed, asked = run(tmp_path, "--review", "01CARD", "look at it")
    assert done.returncode == 0, done.stderr
    assert typed == "look at it (card 01CARD)\n" and asked == "sent eng2 --review 01CARD\n"
    done, _, _ = run(tmp_path, "--review", "01CARD", "--no-card", "x")
    assert done.returncode == 5


def test_a_task_that_waits_is_not_typed_and_its_words_are_on_the_card(tmp_path):
    done, typed, asked = run(tmp_path, "--new", "Fix it", "--after", "01A", "then tidy up")
    assert done.returncode == 0 and typed == "", done
    assert "CARD 01CARD waits; the hub opens it and tells eng2" in done.stdout
    assert asked == "sent eng2 --new Fix it --after 01A --details then tidy up\n"


@pytest.mark.parametrize("code", [1, 2, 4])
def test_a_task_that_waits_is_never_typed_when_its_card_was_not_made(tmp_path, code):
    done, typed, _ = run(tmp_path, "--new", "Fix it", "--when-live", "01A", "go", card_exit=code)
    assert done.returncode != 0 and typed == "", done
