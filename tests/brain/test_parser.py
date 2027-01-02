import pytest

from brain.parser import (
    MAX_PARSE_BYTES,
    RELATION_WHITELIST,
    GenericRelation,
    domain_for,
    normalize_name,
    parse_note,
)


def parse(text, name="Note.md", path=None, **kw):
    return parse_note(text, filename=name, path=path or name, **kw)


FULL = """---
type: project
title: MyHomeBase
aliases: [MHB, myhomebasesolutions.com]
tags: [Startup, "#Priority", startup]
summary: Home-services startup; cofounded; main priority.
status: active
owner: "[[Ayman]]"
relations:
  part_of: "[[Ventures]]"
  works_with: ["[[Kareem]]", "[[Henry|my cofounder]]"]
  depends_on: []
created: 2026-11-20
---

Body text. Links like [[Neo4j]], [[Kareem|my cofounder]], [[AI Agency#Niches]] become edges.
"""


def test_full_note():
    n = parse(FULL, "MyHomeBase.md", "Business/MyHomeBase/MyHomeBase.md")
    assert (n.title, n.type, n.slug) == ("MyHomeBase", "project", "myhomebase")
    assert n.aliases == ["MHB", "myhomebasesolutions.com"]
    assert n.tags == ["startup", "priority"]  # lowercased, '#' stripped, deduped
    assert (n.summary, n.summary_source) == (
        "Home-services startup; cofounded; main priority.",
        "explicit",
    )
    assert n.status == "active" and n.created == "2026-11-20"  # YAML date -> ISO string
    assert n.owner == "Ayman" and n.relations["OWNER"] == ["Ayman"]
    assert n.relations["PART_OF"] == ["Ventures"]
    assert n.relations["WORKS_WITH"] == ["Kareem", "Henry"]
    assert "DEPENDS_ON" not in n.relations  # empty list: no edge
    assert [(link.target, link.count) for link in n.links] == [
        ("Neo4j", 1),
        ("Kareem", 1),
        ("AI Agency", 1),
    ]
    assert n.domain == "business/myhomebase" and n.parse_error is None


def test_no_frontmatter_defaults_and_auto_summary():
    body = "# Heading\n\nFirst paragraph with [[Kareem|my cofounder]] and more\nwrapped text.\n\nSecond."
    n = parse(body, "Plain note.md")
    assert (n.title, n.type) == ("Plain note", "note")
    assert n.summary == "First paragraph with my cofounder and more wrapped text."
    assert n.summary_source == "auto"
    assert n.domain == "inbox"


def test_auto_summary_truncates_to_280():
    n = parse("word " * 200, "Long.md")
    assert len(n.summary) == 280 and n.summary.endswith("…")
    assert parse("x" * 279, "A.md").summary == "x" * 279
    assert len(parse("x" * 281, "A.md").summary) == 280


def test_auto_summary_skips_headings_rules_code_and_comments():
    body = "# T\n\n---\n<!-- hidden -->\n```\ncode here\n```\n\n## Sub\nReal text.\n"
    assert parse(body).summary == "Real text."
    assert (
        parse("# only a heading\n").summary == ""
        and parse("# only a heading\n").summary_source == ""
    )


def test_explicit_summary_capped_at_300():
    n = parse("---\nsummary: " + "y" * 400 + "\n---\nbody")
    assert len(n.summary) == 300 and n.summary_source == "explicit"


def test_link_forms_headings_labels_and_counts():
    body = (
        "[[A]] [[a]] [[A|label]] [[A#Heading]] [[B#H|shown]] [[ C  D ]] [[X^block]] [[|]] [[#only]]"
    )
    n = parse(body, "Self.md")
    got = {link.target: link.count for link in n.links}
    assert got == {"A": 4, "B": 1, "C D": 1, "X": 1}  # one node per target, case-insensitive
    assert [link.target for link in n.links] == ["A", "B", "C D", "X"]  # order of first appearance


def test_table_escaped_pipe_and_attachment_embeds():
    body = "| a |\n| [[Target\\|label]] |\n![[diagram.png]] ![[paper.PDF]] ![[Other note]]"
    got = {link.target for link in parse(body).links}
    assert got == {"Target", "Other note"}


def test_links_in_code_are_ignored():
    body = """Real [[One]].

```python
x = "[[Fenced]]"
```

~~~
[[Tilde]]
~~~

````md
```
[[Nested]]
```
[[StillInside]]
````

Inline `[[Inline]]` and ``double `tick` [[Dbl]]`` are code, [[Two]] is not.
<!-- [[Commented]] -->
After the fences: [[Three]]
"""
    assert [link.target for link in parse(body).links] == ["One", "Two", "Three"]


def test_unclosed_fence_swallows_the_rest():
    assert [link.target for link in parse("[[Before]]\n```\n[[Hidden]]\n").links] == ["Before"]


def test_self_links_dropped_by_title_and_alias():
    n = parse("---\naliases: [Me2]\n---\n[[Self]] [[self]] [[Me2]] [[Other]]", "Self.md")
    assert [link.target for link in n.links] == ["Other"]


def test_aliases_forms():
    assert parse("---\naliases: A, B ,C\n---\n").aliases == ["A", "B", "C"]
    assert parse("---\naliases:\n  - A\n  - a\n  - B\n---\n").aliases == ["A", "B"]
    assert parse("---\naliases: Solo\n---\n").aliases == ["Solo"]
    assert parse("---\naliases:\n---\n").aliases == []


def test_relations_whitelist_unknown_keys_and_key_spelling():
    fm = """---
relations:
  Part-Of: A
  WORKS WITH: [B, C]
  works_at: "[[D]]"
  OWNS: E
  decided_in: F
  about: G
  related_to: H
  owner: I
  collaborates_on: ["[[J]]", K]
  Mentored by: L
  DROP_ALL: M
---
"""
    n = parse(fm)
    assert n.relations == {
        "PART_OF": ["A"],
        "WORKS_WITH": ["B", "C"],
        "WORKS_AT": ["D"],
        "OWNS": ["E"],
        "DECIDED_IN": ["F"],
        "ABOUT": ["G"],
        "RELATED_TO": ["H"],
        "OWNER": ["I"],
    }
    assert set(n.relations) <= set(RELATION_WHITELIST)
    assert n.generic_relations == [
        GenericRelation("collaborates_on", "J"),
        GenericRelation("collaborates_on", "K"),
        GenericRelation("mentored by", "L"),
        GenericRelation("drop_all", "M"),  # arbitrary keys can never become relationship types
    ]


def test_unquoted_wikilinks_in_yaml_are_nested_lists():
    fm = "---\nowner: [[Ayman]]\nrelations:\n  part_of: [[Ventures]]\n  works_with: [[A]]\n---\n"
    n = parse(fm)
    assert n.owner == "Ayman" and n.relations["PART_OF"] == ["Ventures"]
    assert n.relations["WORKS_WITH"] == ["A"] and n.parse_error is None


def test_owner_frontmatter_and_relations_owner_dedupe():
    n = parse('---\nowner: "[[Ayman]]"\nrelations:\n  owner: ayman\n---\n')
    assert n.relations["OWNER"] == ["Ayman"]


def test_relations_not_a_mapping_is_a_warning_not_an_error():
    n = parse("---\nrelations: [a, b]\n---\nbody")
    assert n.relations == {} and n.parse_error is None
    assert any("relations" in w for w in n.warnings)


def test_broken_yaml_is_untyped_note_with_parse_error_but_links_survive():
    n = parse("---\ntype: [unclosed\ntags: : :\n---\nBody with [[Link]].", "Broken.md")
    assert n.parse_error and n.parse_error.startswith("frontmatter:")
    assert (n.title, n.type, n.tags, n.relations) == ("Broken", "note", [], {})
    assert [link.target for link in n.links] == ["Link"] and n.summary == "Body with Link."


def test_non_mapping_frontmatter_is_a_parse_error():
    n = parse("---\n- a\n- b\n---\nBody [[L]]")
    assert n.parse_error and [link.target for link in n.links] == ["L"]


def test_json_looking_note_is_not_treated_as_frontmatter():
    n = parse('{"title": "nope"}\n\n[[L]]', "Json.md")
    assert n.title == "Json" and n.parse_error is None


def test_crlf_bom_and_leading_dashes_without_frontmatter():
    n = parse("﻿---\r\ntype: person\r\n---\r\nHi [[A]]\r\n", "P.md")
    assert n.type == "person" and [link.target for link in n.links] == ["A"]
    n = parse("--- not frontmatter ---\nbody [[A]]")
    assert n.type == "note" and [link.target for link in n.links] == ["A"]


def test_frontmatter_title_type_casing_and_types():
    n = parse("---\ntype: Person\ntitle: 123\nstatus: 7\n---\n", "file.md")
    assert (n.type, n.title, n.status) == ("person", "123", "7")


def test_oversize_and_native_docs_are_metadata_only():
    n = parse("x" * 10, "Big.md", "Business/Big.md", size=MAX_PARSE_BYTES + 1)
    assert n.metadata_only and n.title == "Big" and n.links == [] and n.summary == ""
    assert n.domain == "business" and n.warnings
    n = parse("a" * (MAX_PARSE_BYTES + 1), "Big2.md")
    assert n.metadata_only
    n = parse_note(None, filename="Budget (Sheet)", path="Business/Budget (Sheet)")
    assert n.metadata_only and n.title == "Budget (Sheet)"
    ok = parse("x" * MAX_PARSE_BYTES, "Edge.md")
    assert not ok.metadata_only


def test_domain_rules():
    assert domain_for("Business/MyHomeBase/x.md") == "business/myhomebase"
    assert domain_for("Personal/x.md") == "personal"
    assert (
        domain_for("x.md") == "inbox" and domain_for(None) == "inbox" and domain_for("") == "inbox"
    )
    assert domain_for("_Inbox/x.md") == "system:inbox"
    assert domain_for("_Agents/Spectre/x.md") == "system:agents"
    assert domain_for("_System/a/b/c.md") == "system:system"
    # at most the first two folder levels; deeper folders don't change the domain
    assert domain_for("Business/MyHomeBase/Clients/Acme/x.md") == "business/myhomebase"
    assert domain_for("Business/MyHomeBase/Clients/x.md") == "business/myhomebase"
    assert domain_for("Business/MyHomeBase/x.md") == "business/myhomebase"
    assert domain_for("Business/x.md") == "business"
    assert domain_for("My Area/Sub Folder/x.md") == "my-area/sub-folder"
    assert domain_for("Business\\Win\\x.md") == "business/win"
    # frontmatter wins, normalised
    assert domain_for("Business/x.md", " Business/Sub ") == "business/sub"  # narrows: accepted
    assert domain_for("Business/x.md", "Deen/Quran") == "business"  # another area: ignored
    # `_` only counts at the top level
    assert domain_for("Business/_old/x.md") == "business/old"  # `_` is only special at the top


@pytest.mark.guard
def test_no_hardcoded_area_names():
    for area in ("Zebra", "Quokka/Sub"):
        assert domain_for(f"{area}/x.md") == area.casefold()


def test_helpers():
    assert normalize_name("  Hello   WORLD ") == "hello world"


# ---------------------------------------------------------------- hardening (eng2 review)
import time  # noqa: E402

from brain.parser import MAX_FRONTMATTER_BYTES, MAX_LINKS, resolve_domain  # noqa: E402


def bomb(levels: int) -> str:
    """~330 bytes at 7 levels; expands to 9^levels strings if aliases are honoured."""
    lines = ["a0: &a0 [x,x,x,x,x,x,x,x,x]"]
    for i in range(1, levels):
        lines.append(f"a{i}: &a{i} [" + ",".join([f"*a{i - 1}"] * 9) + "]")
    return "---\n" + "\n".join(lines) + f"\ntags: *a{levels - 1}\n---\nbody [[Link]]"


@pytest.mark.serial
def test_yaml_alias_bomb_is_rejected_fast():
    for levels in (7, 12, 40):
        t0 = time.monotonic()
        n = parse(bomb(levels), "Bomb.md")
        assert time.monotonic() - t0 < 0.1, levels
        assert n.parse_error and "alias" in n.parse_error
        assert n.tags == [] and [link.target for link in n.links] == ["Link"]  # body still indexed


def test_anchors_without_aliases_are_rejected_too():
    n = parse("---\ntitle: &t Hi\n---\nbody")
    assert n.parse_error and n.title == "Note"


@pytest.mark.serial
def test_deeply_nested_and_huge_values_are_bounded():
    t0 = time.monotonic()
    nested = "[" * 200 + "x" + "]" * 200
    n = parse(
        f"---\ntags: {nested}\naliases: [" + ",".join(f"a{i}" for i in range(1500)) + "]\n---\n"
    )
    assert time.monotonic() - t0 < 0.5 and n.parse_error is None
    assert len(n.aliases) <= 50 and any("aliases" in w for w in n.warnings)
    assert n.tags == []  # 200 levels deep: ignored (MAX_NESTING)
    assert parse("---\ntags: [[[x]]]\n---\n").tags == ["x"]  # 3 levels: kept
    assert parse("---\ntags: [[[[[x]]]]]\n---\n").tags == []  # 5 levels: dropped


def test_frontmatter_block_is_capped_at_16kb():
    big = "---\nsummary: " + "x" * (MAX_FRONTMATTER_BYTES + 10) + "\n---\nbody [[L]]"
    n = parse(big)
    assert n.parse_error and "16 KB" in n.parse_error and [link.target for link in n.links] == ["L"]
    ok = "---\nsummary: " + "x" * 5000 + "\n---\n"
    assert parse(ok).parse_error is None


def test_declared_domain_may_only_narrow():
    path = "Private/Vault/x.md"
    # equal or under the folder domain: accepted
    assert resolve_domain(path, "private/vault") == ("private/vault", None)
    assert resolve_domain("Private/x.md", "Private/Vault") == ("private/vault", None)
    assert resolve_domain("Private/x.md", "private") == ("private", None)
    # widening, forging, other areas, system:, odd charsets, too deep: ignored with a warning
    for bad in (
        "public",
        "system:secrets",
        "business/x",
        "Private/Vault/Deep",
        "a b/../c",
        "priv@te",
    ):
        dom, warn = resolve_domain(path, bad)
        assert dom == "private/vault" and warn, bad
    # a prefix of the folder domain is WIDER than the folder: refused
    dom, warn = resolve_domain("Private/Vault/x.md", "private")
    assert dom == "private/vault" and warn
    # empty declarations are simply absent
    assert resolve_domain(path, "") == ("private/vault", None)
    # a note in a _ folder keeps system:<name>; it cannot declare another system domain
    assert resolve_domain("_Inbox/x.md", "system:secrets")[0] == "system:inbox"
    assert resolve_domain("_Inbox/x.md", "system:inbox")[0] == "system:inbox"  # ':' never accepted
    # root notes (inbox) can only declare inbox or under it
    assert resolve_domain("x.md", "business")[0] == "inbox"
    n = parse("---\ndomain: public\n---\n", "x.md", "Private/Vault/x.md")
    assert n.domain == "private/vault" and any("domain" in w for w in n.warnings)
    n = parse("---\ndomain: Private/Vault\n---\n", "x.md", "Private/Vault/Deep/x.md")
    assert n.domain == "private/vault" and not n.warnings
    n = parse("---\ndomain: " + "z" * 80 + "\n---\n", "x.md", "Z/x.md")
    assert n.domain == "z"


def test_field_and_link_caps():
    many = " ".join(f"[[T{i}]]" for i in range(MAX_LINKS + 50))
    n = parse(many)
    assert len(n.links) == MAX_LINKS and any("links" in w for w in n.warnings)
    n = parse(
        "---\ntitle: " + "t" * 500 + "\ntype: " + "y" * 100 + "\nstatus: " + "s" * 500 + "\n---\n"
    )
    assert len(n.title) == 200 and len(n.type) == 40 and len(n.status or "") == 200
    n = parse("---\ntags: [" + ",".join(f"t{i}" for i in range(80)) + ", " + "z" * 70 + "]\n---\n")
    assert len(n.tags) == 50 and all(len(t) <= 64 for t in n.tags)
    rel = "relations:\n  works_with: [" + ",".join(f"p{i}" for i in range(150)) + "]"
    n = parse(f"---\n{rel}\n---\n")
    assert len(n.relations["WORKS_WITH"]) == 100
    assert not parse("[[" + "x" * 300 + "]]").links  # absurd link target ignored


def test_inline_code_does_not_cross_paragraphs():
    body = "Intro `tick\n\nSee [[Hidden]]\n\nother ` tick\n\n[[Visible]]"
    assert [link.target for link in parse(body).links] == ["Hidden", "Visible"]
    # but a span inside one paragraph (even across a line break) is still code
    assert [link.target for link in parse("a `[[In\ncode]]` b [[Out]]").links] == ["Out"]


def test_indented_code_blocks_are_ignored_but_list_continuations_are_not():
    body = (
        "[[Before]]\n\n    [[Indented]]\n    more\n\n[[After]]\n\n- item\n\n    [[NestedInList]]\n"
    )
    assert [link.target for link in parse(body).links] == ["Before", "After", "NestedInList"]
    assert [link.target for link in parse("    [[AtStart]]\n[[Real]]").links] == ["Real"]
    # a paragraph continuation line indented four spaces is not code
    assert [link.target for link in parse("text\n    [[Cont]]").links] == ["Cont"]


# ---------------------------------------------------------------- private notes and superseded_by
from brain.parser import is_private_head  # noqa: E402


def test_visibility_private_notes_yield_nothing_but_the_flag():
    for fm in (
        "visibility: private",
        "visibility: Private",
        "visibility:private",
        'visibility: "private"',
        "  VISIBILITY : 'private'  ",
    ):
        n = parse(
            f"---\ntitle: Secret Title\nsummary: secret summary\n{fm}\n---\nbody [[Link]]", "S.md"
        )
        assert (
            n.private and n.title == "" and n.summary == "" and n.links == [] and n.relations == {}
        )
    # fail closed: broken YAML (or an alias bomb) that still contains the flag is private
    assert parse("---\ntype: [oops\nvisibility: private\n---\nbody").private
    assert parse(
        bomb(7).replace("body [[Link]]", "").replace("\n---\n", "\nvisibility: private\n---\n", 1)
    ).private
    # not private
    for fm in (
        "visibility: public",
        "visibility: privateer",
        "note: visibility: private",
        "tags: [private]",
    ):
        assert not parse(f"---\n{fm}\n---\nbody").private, fm
    assert not parse("visibility: private\n\nno frontmatter fence").private
    assert not parse("body\n---\nvisibility: private\n---\n").private  # not at the top


def test_is_private_head_works_on_a_truncated_download():
    head = "---\nvisibility: private\ntitle: X\nsummary: " + "x" * 100 + "\n---\nbody"
    assert is_private_head(head[:40])  # cut inside the frontmatter: closing fence missing
    assert not is_private_head("---\ntitle: X\n")


def test_superseded_by_is_a_whitelisted_relation():
    n = parse('---\nrelations:\n  superseded_by: "[[New Plan]]"\n  Superseded-By: Newer\n---\n')
    assert n.relations["SUPERSEDED_BY"] == ["New Plan", "Newer"]
    assert n.generic_relations == []
    assert "SUPERSEDED_BY" in RELATION_WHITELIST


# ---------------------------------------------------------------- domain segments are grantable
@pytest.mark.parametrize(
    "folder,slug",
    [
        ("R&D", "r-d"),
        ("Résumé", "resume"),
        ("Q4_Plan", "q4-plan"),
        ("v1.2", "v1-2"),
        ("My  Home Base", "my-home-base"),
        ("  Spaced  ", "spaced"),
        ("Ünïcödé", "unicode"),
        ("日本語", "folder"),  # nothing ascii left: still a valid segment
        ("---", "folder"),
        ("a" * 100, "a" * 64),
    ],
)
def test_folder_names_become_grantable_segments(folder, slug):
    assert domain_for(f"{folder}/x.md") == slug


@pytest.mark.guard
def test_every_domain_scope_regex_accepts_every_possible_domain():
    """The parser's domains and the hub's `brain:read:<domain>` scopes use one vocabulary."""
    import itertools

    from hub.auth import scopes as sc

    names = ["R&D", "Résumé", "Q4_Plan", "v1.2", "日本語", "a b", "x" * 99, "Business", "-", "_x"]
    for a, b in itertools.product(names, names):
        for path in (f"{a}/x.md", f"{a}/{b}/x.md", f"{a}/{b}/deep/x.md"):
            domain = domain_for(path)
            if domain.startswith("system:"):
                continue
            assert sc.split_domain_scope(f"brain:read:{domain}") is not None, (path, domain)
            assert sc.normalize([f"brain:read_content:{domain}"])
    assert domain_for("_Résumé & Co/x.md") == "system:resume-co"


def test_declared_domain_is_slugified_like_folders():
    assert resolve_domain("R&D/Labs/x.md", "R&D/Labs")[0] == "r-d/labs"
    assert resolve_domain("Résumé/x.md", "Résumé")[0] == "resume"
    assert resolve_domain("Résumé/x.md", "Resume/Sub")[0] == "resume/sub"


@pytest.mark.guard
def test_the_shipped_note_template_parses_cleanly_and_is_not_private():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[2] / "templates" / "note-template.md").read_text()
    n = parse(text, "Template.md")
    assert n.parse_error is None and not n.private and n.type == "concept"
    assert (
        n.relations == {} and n.generic_relations == []
    )  # every relation in the template is empty
    # the template's keys are exactly the whitelist the parser accepts
    for key in ("part_of", "works_with", "works_at", "owns", "depends_on", "decided_in", "about",
                "related_to", "superseded_by"):  # fmt: skip
        assert key in text and key.upper() in RELATION_WHITELIST
    conv = (Path(__file__).resolve().parents[2] / "templates" / "BRAIN-CONVENTIONS.md").read_text()
    for needle in (
        "visibility: private",
        "_Private/",
        "superseded_by",
        "as-of date",
        "One owner per kind of data",
    ):
        assert needle in conv, needle
