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
    assert domain_for("Business/x.md", "  Deen/Quran ") == "deen/quran"
    n = parse("---\ndomain: School\n---\n", "x.md", "Business/x.md")
    assert n.domain == "school"
    # `_` only counts at the top level
    assert domain_for("Business/_old/x.md") == "business/_old"


def test_no_hardcoded_area_names():
    for area in ("Zebra", "Quokka/Sub"):
        assert domain_for(f"{area}/x.md") == area.casefold()


def test_helpers():
    assert normalize_name("  Hello   WORLD ") == "hello world"
