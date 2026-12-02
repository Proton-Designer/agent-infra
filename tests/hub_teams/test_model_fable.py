"""MODEL-FABLE: `fable` is a model choice like opus, sonnet and haiku: the spec accepts it, the launcher passes it to claude as
`--model fable` (the alias works on this Mini: `claude --model fable -p 'say ok'`), and an unknown model is still refused."""

import pytest

from hub_teams import launcher
from hub_teams.spec import MODELS, SpecError, parse_spec
from tests.hub_teams.test_spec_charter import base


def test_fable_is_listed_first_and_every_old_model_still_works():
    assert MODELS == ("fable", "opus", "sonnet", "haiku")


def test_a_fable_member_is_accepted_and_launched_with_the_fable_model(tmp_path):
    d = base(tmp_path)
    d["members"][1]["model"] = "fable"
    spec = parse_spec(d, roots=(tmp_path,))
    assert spec.members[1].model == "fable"
    sh = launcher.render_launch_sh(spec, spec.members[1], "http://127.0.0.1:8700")
    assert "--model fable" in sh and "--model opus" not in sh.split("--model fable")[0]
    other = launcher.render_launch_sh(spec, spec.members[0], "http://127.0.0.1:8700")
    assert f"--model {spec.members[0].model}" in other  # the others keep theirs


@pytest.mark.parametrize("model", ["opus", "sonnet", "haiku", "claude-fable-5-2"])
def test_the_other_models_and_full_ids_still_parse(tmp_path, model):
    d = base(tmp_path)
    d["members"][0]["model"] = model
    assert parse_spec(d, roots=(tmp_path,)).members[0].model == model


def test_an_unknown_model_is_still_refused(tmp_path):
    d = base(tmp_path)
    d["members"][0]["model"] = "gpt-5"
    with pytest.raises(SpecError, match="fable, opus, sonnet, haiku"):
        parse_spec(d, roots=(tmp_path,))
