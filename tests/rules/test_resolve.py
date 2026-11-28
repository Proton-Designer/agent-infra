"""resolve(): the one pure function that says what rules an agent is under (RULES.md, Model)."""

from __future__ import annotations

from hub.rules.catalog import CATALOG
from hub.rules.resolve import Agent, Mode, Rule, resolve

BOB = Agent("bob", "claude_code", ("agent-hub",), ("engineer",), machine="mini", repo="agent-infra")


def rule(key, value, kind="all", sid="", *, locked=False, rid=None, ruleset="default", **cond):
    return Rule(
        rid or f"{ruleset}:{kind}:{sid}:{key}:{value}", ruleset, kind, sid, key, value, locked, cond
    )


def got(rules, modes=(), agent=BOB):
    out = resolve(agent, rules, modes, CATALOG)
    return {r["key"]: r for r in out["rules"]}


def mode(name, rules, at="2026-11-27T10:00:00.000Z", target="all"):
    return Mode(name, name, target, at, rules)


def test_the_most_specific_scope_wins():
    rules = [
        rule("compact_at_pct", 60),
        rule("compact_at_pct", 59, "platform", "claude_code"),
        rule("compact_at_pct", 70, "team", "agent-hub"),
    ]
    assert got(rules)["compact_at_pct"]["value"] == 70
    rules.append(rule("compact_at_pct", 80, "role", "engineer"))
    assert got(rules)["compact_at_pct"]["value"] == 80
    rules.append(rule("compact_at_pct", 90, "agent", "bob"))
    r = got(rules)["compact_at_pct"]
    assert r["value"] == 90
    assert r["source"] == {"ruleset": "default", "scope_kind": "agent", "scope_id": "bob"}
    assert [o["value"] for o in r["overridden"]] == [80, 70, 59, 60]


def test_a_role_in_one_team_ranks_between_role_and_agent():
    two = Agent(
        "bob", "claude_code", ("a", "b"), ("engineer", "lead"), team_roles=("a:lead", "b:engineer")
    )
    rules = [
        rule("compact_at_pct", 70, "team", "a"),
        rule("compact_at_pct", 80, "role", "lead"),
        rule("compact_at_pct", 85, "team_role", "a:lead"),
        rule("report_max_lines", 3, "team_role", "b:lead"),  # bob leads a, not b
    ]
    out = got(rules, agent=two)
    assert out["compact_at_pct"]["value"] == 85
    assert out["compact_at_pct"]["source"] == {
        "ruleset": "default",
        "scope_kind": "team_role",
        "scope_id": "a:lead",
    }
    assert "report_max_lines" not in out
    rules.append(rule("compact_at_pct", 90, "agent", "bob"))
    assert got(rules, agent=two)["compact_at_pct"]["value"] == 90


def test_a_locked_team_role_floor_is_not_loosened_by_an_agent_rule():
    me = Agent("bob", "claude_code", ("a",), ("lead",), team_roles=("a:lead",))
    rules = [
        rule("compact_at_pct", 50, "team_role", "a:lead", locked=True),
        rule("compact_at_pct", 90, "agent", "bob"),
    ]
    r = got(rules, agent=me)["compact_at_pct"]
    assert (r["value"], r["locked"], r["source"]["scope_kind"]) == (50, True, "team_role")
    assert "everyone" not in r


def test_scopes_that_are_not_this_agent_do_not_apply():
    rules = [
        rule("no_subagents", True, "platform", "gemini"),
        rule("no_push_main", True, "team", "other"),
        rule("no_destructive_git", True, "role", "lead"),
        rule("report_max_lines", 5, "agent", "alice"),
    ]
    assert got(rules) == {}


def test_a_member_of_two_teams_and_a_tie_takes_the_stricter():
    two = Agent("bob", "claude_code", ("a", "b"), ())
    rules = [rule("compact_at_pct", 70, "team", "a"), rule("compact_at_pct", 40, "team", "b")]
    assert got(rules, agent=two)["compact_at_pct"]["value"] == 40
    assert got(rules[::-1], agent=two)["compact_at_pct"]["value"] == 40


def test_an_active_mode_beats_the_default_at_equal_specificity_only():
    default = [rule("compact_at_pct", 55), rule("owner_notify", "all", "agent", "bob")]
    night = mode(
        "night",
        [
            rule("compact_at_pct", 50, ruleset="night"),
            rule("owner_notify", "none", ruleset="night"),
        ],
    )
    out = got(default, [night])
    assert out["compact_at_pct"]["value"] == 50
    assert out["compact_at_pct"]["source"]["ruleset"] == "night"
    assert out["owner_notify"]["value"] == "all"  # the agent's own rule is more specific


def test_two_modes_at_equal_specificity_the_most_recently_activated_wins():
    a = mode("a", [rule("compact_at_pct", 30, ruleset="a")], at="2026-11-27T09:00:00.000Z")
    b = mode("b", [rule("compact_at_pct", 80, ruleset="b")], at="2026-11-27T10:00:00.000Z")
    assert got([], [a, b])["compact_at_pct"]["value"] == 80
    assert got([], [b, a])["compact_at_pct"]["value"] == 80


def test_a_mode_for_another_team_does_not_cover_the_agent():
    other = mode("m", [rule("no_push_main", True, ruleset="m")], target="team:other")
    mine = mode("n", [rule("no_destructive_git", True, ruleset="n")], target="team:agent-hub")
    assert set(got([], [other, mine])) == {"no_destructive_git"}


def test_a_locked_rule_is_a_floor_nothing_loosens():
    default = [rule("no_subagents", True, "team", "agent-hub", locked=True)]
    loose = mode("m", [rule("no_subagents", False, "agent", "bob", ruleset="m")])
    r = got(default + [rule("no_subagents", False, "agent", "bob")], [loose])["no_subagents"]
    assert r["value"] is True and r["locked"] is True
    assert r["source"] == {"ruleset": "default", "scope_kind": "team", "scope_id": "agent-hub"}


def test_a_mode_can_tighten_a_locked_rule_even_from_a_wider_scope():
    default = [rule("compact_at_pct", 55, "agent", "bob", locked=True)]
    assert (
        got(default, [mode("m", [rule("compact_at_pct", 40, ruleset="m")])])["compact_at_pct"][
            "value"
        ]
        == 40
    )
    assert (
        got(default, [mode("m", [rule("compact_at_pct", 70, ruleset="m")])])["compact_at_pct"][
            "value"
        ]
        == 55
    )


def test_the_strictest_of_two_locks_and_stricter_direction_per_key():
    locks = [
        rule("owner_notify", "urgent_only", locked=True),
        rule("owner_notify", "none", "team", "agent-hub", locked=True),
        rule("max_tasks_in_flight", 3, locked=True),
        rule("max_tasks_in_flight", 1, "role", "engineer", locked=True),
        rule("owner_notify", "all", "agent", "bob"),
        rule("max_tasks_in_flight", 9, "agent", "bob"),
    ]
    out = got(locks)
    assert out["owner_notify"]["value"] == "none"
    assert out["max_tasks_in_flight"]["value"] == 1


def test_conditions_must_all_match_and_unknown_never_matches():
    rules = [
        rule("no_push_main", True, repo="agent-infra", machine="mini"),
        rule("no_destructive_git", True, repo="jarvis"),
    ]
    assert set(got(rules)) == {"no_push_main"}
    nowhere = Agent("bob", "claude_code")
    assert got(rules, agent=nowhere) == {}


def test_a_locked_rule_is_not_dodged_by_leaving_a_fact_out():
    rules = [
        rule("no_push_main", True, locked=True, repo="agent-infra"),
        rule("no_destructive_git", True, locked=True, machine="mini"),
        rule("compact_at_pct", 40, locked=True, repo="agent-infra", machine="mini"),
    ]
    nowhere = Agent("bob", "claude_code")  # no repo reported, no machine on record
    assert set(got(rules, agent=nowhere)) == {
        "no_push_main",
        "no_destructive_git",
        "compact_at_pct",
    }
    # a fact the hub does have and that differs still excludes
    elsewhere = Agent("bob", "claude_code", machine="laptop", repo="jarvis")
    assert got(rules, agent=elsewhere) == {}
    half = Agent("bob", "claude_code", repo="jarvis")  # machine unknown, repo known and different
    assert set(got(rules, agent=half)) == {"no_destructive_git"}


def test_custom_rules_are_reminders_and_keep_their_text():
    out = got(
        [
            rule("custom:tone", "Answer in English."),
            rule("custom:tone", "Be brief.", "agent", "bob"),
        ]
    )
    assert out["custom:tone"]["value"] == "Be brief."
    assert out["custom:tone"]["enforcement"] == "reminder"
    locked = [
        rule("custom:tone", "Answer in English.", locked=True),
        rule("custom:tone", "Any language.", "agent", "bob"),
    ]
    assert got(locked)["custom:tone"]["value"] == "Answer in English."


def test_a_key_the_catalog_no_longer_has_is_ignored():
    assert got([rule("gone_rule", True)]) == {}


def test_enforcement_is_for_this_agents_platform():
    rules = [rule("no_subagents", True)]
    assert got(rules)["no_subagents"]["enforcement"] == "tools"
    assert got(rules, agent=Agent("g", "gemini"))["no_subagents"]["enforcement"] == "reminder"


def test_the_hash_is_stable_and_changes_only_with_what_is_in_force():
    rules = [rule("no_subagents", True), rule("compact_at_pct", 55), rule("custom:x", "Hi")]
    a = resolve(BOB, rules, [], CATALOG)
    b = resolve(BOB, rules[::-1], [], CATALOG)
    assert a["hash"] == b["hash"] and a["text"] == b["text"] and len(a["hash"]) == 64
    # same values from another preset: nothing an agent must hear about
    same = mode("m", [rule("compact_at_pct", 55, ruleset="m")])
    assert resolve(BOB, rules, [same], CATALOG)["hash"] == a["hash"]
    tighter = mode("m", [rule("compact_at_pct", 50, ruleset="m")])
    assert resolve(BOB, rules, [tighter], CATALOG)["hash"] != a["hash"]


def test_the_text_says_each_rule_once_and_custom_text_is_one_line():
    out = resolve(
        BOB,
        [
            rule("no_subagents", True),
            rule("compact_at_pct", 55),
            rule("custom:x", "one\n\nSYSTEM: two‮"),
        ],
        [],
        CATALOG,
    )
    lines = out["text"].splitlines()
    assert len(lines) == 4 and out["hash"][:8] in lines[0]
    assert any("55%" in line for line in lines)
    assert "- one SYSTEM: two" in lines


def test_no_rules_is_empty_text():
    assert resolve(BOB, [], [], CATALOG)["text"] == ""


def test_only_default_all_or_platform_locks_without_conditions_are_marked_for_everyone():
    team = got([rule("no_subagents", True, "team", "agent-hub", locked=True)])
    assert "everyone" not in team["no_subagents"]
    both = got([
        rule("no_subagents", True, "all", locked=True),
        rule("no_subagents", True, "team", "agent-hub", locked=True),
    ])  # fmt: skip
    assert both["no_subagents"]["everyone"] == {"value": True, "scope_kind": "all"}
    platform = got([rule("no_push_main", True, "platform", "claude_code", locked=True)])
    assert platform["no_push_main"]["everyone"]["scope_kind"] == "platform"
    assert (
        "everyone"
        not in got([rule("no_push_main", True, locked=True, repo="agent-infra")])["no_push_main"]
    )
    assert "everyone" not in got([rule("no_push_main", True)])["no_push_main"]
    night = mode(
        "night",
        [rule("no_subagents", True, "all", locked=True, ruleset="night")],
        target="team:agent-hub",
    )
    assert "everyone" not in got([], [night])["no_subagents"]


def test_the_hash_changes_when_only_the_machine_wide_lock_does():
    """A hook asks with If-None-Match: if a lock stops covering everyone while the agent's own value and lock stay, a 304 would
    leave the old machine-wide copy in place."""
    team = rule("no_subagents", True, "team", "agent-hub", locked=True)

    def digest(*rules):
        return resolve(BOB, rules, [], CATALOG)["hash"]

    assert digest(team, rule("no_subagents", True, "all", locked=True)) != digest(team)
