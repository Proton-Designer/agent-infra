"""START-CHAIN I8: a bad line in prod.env no longer stops every service for good. The settings a service stayed up on are kept as
run/prod.env.good; a later start that cannot load prod.env uses that copy when it says so, and otherwise only says it would."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from ops.__main__ import _to_keep
from ops.__main__ import main as ops_main
from ops.config import EX_CONFIG, ConfigError, load_site, set_setting, settings_row
from tests.ops.test_ops import REPO, lay_for, secret

GOOD = "HUB_RATE_SECONDS=5\n"
BAD = "HUB_RATE_SECONDS=9\nthis is not a setting hunter2\n"


def files(tmp_path, monkeypatch, env: str, good: str | None = None):
    lay = lay_for(tmp_path)
    secret(lay.prod_env, env)
    if good is not None:
        secret(lay.data / "run" / "prod.env.good", good)
    monkeypatch.setenv("AGENT_INFRA_DATA", str(lay.data))
    monkeypatch.setenv("AGENT_INFRA_UV", "/usr/bin/uv")
    monkeypatch.setenv("AGENT_INFRA_FAIL_SLEEP", "0")
    return lay


@pytest.mark.parametrize("switch", ["", "HUB_SETTINGS_FALLBACK=practice\n"])
def test_not_switched_on_it_says_it_would_and_refuses_as_before(tmp_path, monkeypatch, switch):
    lay = files(tmp_path, monkeypatch, BAD, GOOD + switch)
    said: list[str] = []
    with pytest.raises(ConfigError, match="line 2"):
        load_site(lay.prod_env, said.append)
    assert len(said) == 1 and said[0].startswith("would start on the good copy")
    assert "line 2" in said[0] and "hunter2" not in said[0]  # the line's number, never its text
    assert settings_row(lay.prod_env)[0] == "down"


def test_switched_on_the_good_copy_is_used_and_the_wrong_line_named(tmp_path, monkeypatch, capsys):
    lay = files(tmp_path, monkeypatch, BAD, GOOD + "HUB_SETTINGS_FALLBACK=on\n")
    said: list[str] = []
    site, fell_back = load_site(lay.prod_env, said.append)
    assert fell_back and site["HUB_RATE_SECONDS"] == "5" and "line 2" in said[0]
    assert settings_row(lay.prod_env)[0] == "warn"
    secret(lay.hub_db, "")  # a hub start asks only that its database is there
    assert ops_main(["run", "hub", "--dry-run"]) == 0
    out = capsys.readouterr()
    assert "HUB_RATE_SECONDS=5" in out.out and "line 2" in out.err


@pytest.mark.parametrize("good", [None, "also broken\n"])
def test_without_a_good_copy_that_loads_the_start_is_refused(tmp_path, monkeypatch, capsys, good):
    lay = files(tmp_path, monkeypatch, BAD, good)
    with pytest.raises(ConfigError, match="line 2"):
        load_site(lay.prod_env, lambda _word: pytest.fail("nothing to fall back on"))
    assert ops_main(["run", "hub"]) == EX_CONFIG
    assert "refusing to start: prod.env line 2" in capsys.readouterr().err


def test_a_good_file_is_read_as_it_is_and_set_aside_for_keeping(tmp_path, monkeypatch):
    lay = files(tmp_path, monkeypatch, GOOD, "HUB_RATE_SECONDS=1\nHUB_SETTINGS_FALLBACK=on\n")
    assert load_site(lay.prod_env, pytest.fail) == ({"HUB_RATE_SECONDS": "5"}, False)
    flags = _to_keep(lay, "hub", GOOD)
    aside = lay.data / "run" / "prod.env.hub.try"
    assert flags == ["--good", str(aside)] and aside.read_text() == GOOD
    assert aside.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("stays, kept", [(1.5, True), (0.0, False)])
def test_only_a_service_that_stays_up_makes_its_settings_the_good_copy(tmp_path, stays, kept):
    aside = secret(tmp_path / "prod.env.hub.try", GOOD)
    code = (
        f"import sys; sys.path.insert(0, {str(REPO / 'ops')!r}); import supervise; "
        f"sys.exit(supervise.run(['/bin/sleep', '{stays}'], good={str(aside)!r}, healthy=0.5))"
    )
    assert subprocess.run([sys.executable, "-I", "-S", "-c", code], timeout=30).returncode == 0
    good = tmp_path / "prod.env.good"
    assert good.exists() is kept and aside.exists() is not kept
    if kept:
        assert good.read_text() == GOOD and good.stat().st_mode & 0o777 == 0o600


def test_set_writes_only_what_still_loads(tmp_path, monkeypatch, capsys):
    lay = files(tmp_path, monkeypatch, "# mine\nHUB_A=1\nHUB_B=2\nHUB_A=3\n")
    assert ops_main(["set", "HUB_A", "4"]) == 0
    assert lay.prod_env.read_text() == "# mine\nHUB_A=1\nHUB_B=2\nHUB_A=4\n"  # the last line wins
    assert ops_main(["set", "HUB_NEW", "x"]) == 0 and lay.prod_env.read_text().endswith(
        "HUB_NEW=x\n"
    )
    assert lay.prod_env.stat().st_mode & 0o777 == 0o600
    before = lay.prod_env.read_text()
    for key, value in (("PATH", "/x"), ("HUB_X", "a\nHUB_B=9"), ("HUB_SIGNING_KEY", "hunter2")):
        assert ops_main(["set", key, value]) == 1
    assert lay.prod_env.read_text() == before and "hunter2" not in capsys.readouterr().err
    assert sorted(os.listdir(lay.data)) == ["prod.env"]  # no half-written file left behind
    secret(lay.prod_env, BAD)
    with pytest.raises(ConfigError, match="line 2"):
        set_setting(lay.prod_env, "HUB_B", "3")
    assert lay.prod_env.read_text() == BAD


def test_prod_sh_offers_set():
    text = (REPO / "scripts" / "prod.sh").read_text()
    assert 'ops set "$1" "$2"' in text and "scripts/prod.sh set KEY VALUE" in text
