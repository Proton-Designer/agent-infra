"""The drill's ordinary days: what counts as the keeper acting, and that its planted row really cuts the quiet rule."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.breakit import rows_days
from tests.scripts.test_breakit_deploy import shim  # noqa: F401 (the fixture)

REPO = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "line",
    [
        "hub: term (it has not answered for 3 looks)",
        "hub: kill (it did not stop when asked)",
        "hub: load (it is installed, but not loaded, and nobody noted why)",
        "neo4j: would restart it (it has not answered for 5 looks)",
        "hub: gave up (it has not answered for 3 looks)",
        "team-supervisor: said so (The team supervisor keeps restarting)",
        "heartbeat: started it again (it had not come to its end for 5 minutes)",
        "hub: term did not work (launchctl could not signal it)",
    ],
)
def test_a_step_or_a_word_to_ayman_counts(line):
    assert rows_days.restarts([line]) == [line]


def test_that_something_is_well_again_does_not():
    assert not rows_days.restarts(
        ["hub: term (it answers again)", "hub:  (healthy for 30 minutes)"]
    )


def test_the_planted_keeper_has_the_deploy_rule_cut_out(tmp_path):
    c = SimpleNamespace(data=tmp_path, repo=REPO)
    rows_days.keeper_without_quiet(c)  # type: ignore[arg-type]
    good = tmp_path / "run" / "keeper.good"
    text = (good / "keeper_run.py").read_text()
    assert "deploying=False" in text and "hold.deploying(" not in text
    assert (good / "keeper.py").read_bytes() == (REPO / "ops" / "keeper.py").read_bytes()


def test_the_local_models_job_is_the_copys_once_it_has_a_stand_in(shim):  # noqa: F811
    root, run = shim
    domain = f"gui/{os.getuid()}"
    assert run("kill", "SIGTERM", f"{domain}/sh.brew.ollama")[0] == 64
    (root / "state" / "ollama_standin").write_text("")
    assert run("kill", "SIGTERM", f"{domain}/sh.brew.ollama") == (
        0,
        f"kill SIGTERM {domain}/com.agent-infra-drill.ollama",
    )
    assert run("print", f"{domain}/sh.brew.postgresql")[0] == 64
