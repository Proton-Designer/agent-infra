"""TEXT-MENTION: "@name" written in a room message reaches that member, or the sender is told it did not."""

import asyncio
import json
import time

import pytest

from hub.db.util import now
from hub.limits import manager
from hub.messages import text_mentions
from tests.hubtest import as_, hub

GUESTS = ("duet-persona", "duet-persona-2", "elsewhere")


@pytest.fixture
async def env(tmp_path):
    async with hub(tmp_path) as (client, db):
        async with db.write() as c:
            row = await (await c.execute("SELECT id FROM rooms WHERE name='#general'")).fetchone()
            assert row is not None
            general = row[0]
            for name in GUESTS:
                await c.execute(
                    "INSERT INTO agents(id, kind, lifecycle, trust_tier, scopes, contact_policy, created_at)"
                    " VALUES (?, 'sdk_worker', 'permanent', 'local', '[]', 'open', ?)",
                    (name, now()),
                )
            for name in GUESTS[:2]:  # "elsewhere" exists and is not in the room
                await c.execute(
                    "INSERT INTO members(room_id, agent_id, role, joined_at) VALUES (?,?,'member',?)",
                    (general, name, now()),
                )
            await c.execute(
                "INSERT INTO agent_aliases(alias, agent_id, created_at) VALUES ('duet','duet-persona',?)",
                (now(),),
            )
        yield client, db


async def post(c, who, text, **kw):
    r = await c.post("/v1/rooms/%23general/messages", json={"body": text, **kw}, headers=as_(who))
    assert r.status_code == 201, r.text
    return r.json()


async def stored(db, sent):
    row = await db.fetchone("SELECT mentions, cc FROM messages WHERE id=?", (sent["id"],))
    return json.loads(row["mentions"] or "[]"), json.loads(row["cc"] or "[]")


@pytest.mark.parametrize(
    "text",
    [  # how #9809, #9812 and #9837 were written: the name first, nothing in `mentions`
        "@duet-persona one `make check` when you can",
        "@duet-persona take back my `make check`",
        "@duet-persona the final head for one `make check`",
    ],
)
async def test_the_messages_that_reached_nobody(env, text):
    c, db = env
    sent = await post(c, "alice", text)
    assert sent["mentioned_from_text"] == ["duet-persona"]
    assert (await stored(db, sent))[0] == ["duet-persona"]


@pytest.mark.parametrize(
    "text,meant",
    [
        ("hello @bob.", ["bob"]),
        ("(@bob) and **@carol**, @Bob again", ["bob", "carol"]),
        ("@duet-persona-2 only", ["duet-persona-2"]),
        ("@duet-persona's turn", ["duet-persona"]),
        ("@duet-persona-3 is nobody", []),
        ("`@bob` in code", []),
        ("``a ` @bob`` in code", []),
        ("```\n@bob\n```\nafter", []),
        ("~~~\n@bob\n~~~\n@carol", ["carol"]),
        ("```\n@bob, never closed", []),
        ("> @bob said\n  | @carol | row |", []),
        ("> quoted\n@bob answered", ["bob"]),
        ("a lone ` and then @bob", ["bob"]),
        ("mail a@bob or x.@bob.com", []),
        ("https://x.example/@bob and @bob/pkg and \\@bob", []),
        ("@bob-team/sdk", []),
        ("@everyone look", []),
        ("@bobé", []),
        ("https://x.com/?to=@bob", []),
        ("page#@bob", []),
        ("[x](mailto:@bob)", []),
        ("<https://x.com/?c=@bob>", []),
        ("see www.x.com/a(@bob) and x.com/?to=@bob&cc=@carol", []),
        ('[the page](docs/a(1).md "for @bob")', []),
        ("[@bob](https://x.com) wrote it", ["bob"]),
        ("read https://x.com/a then @bob", ["bob"]),
    ],
)
def test_what_is_a_name_in_a_text(text, meant):
    known = {"bob", "carol", "duet-persona", "duet-persona-2"}
    found = [n if n in known else n.rstrip(".-_") for n in text_mentions.names(text)]
    assert [n for n in found if n in known] == meant


async def test_an_alias_a_guest_outside_and_the_sender(env):
    c, db = env
    sent = await post(c, "alice", "@duet and @Elsewhere, from @alice, also @no-such-one")
    assert sent["mentioned_from_text"] == ["duet-persona"] and sent["not_in_room"] == ["elsewhere"]
    assert (await stored(db, sent))[0] == ["duet-persona"]


async def test_a_name_in_cc_stays_cc_and_a_field_mention_is_not_doubled(env):
    c, db = env
    sent = await post(
        c, "alice", "@bob do it, @carol for you to know", mentions=["bob"], cc=["carol"]
    )
    assert "mentioned_from_text" not in sent
    assert await stored(db, sent) == (["bob"], ["carol"])


async def test_everyone_in_the_text_rings_nobody_and_a_dm_is_not_read(env):
    c, db = env
    assert await stored(db, await post(c, "alice", "@everyone stop")) == ([], [])
    r = await c.post("/v1/dm/bob/messages", json={"body": "ask @carol"}, headers=as_("alice"))
    assert r.status_code == 201 and "mentioned_from_text" not in r.json()
    assert (await stored(db, r.json()))[0] == []


async def test_the_hubs_own_words_are_not_read(env):
    _, db = env
    from hub.auth.deps import AuthContext
    from hub.limits.manager import Limits
    from hub.messages import service

    ctx = AuthContext(
        agent_id="alice", kind="claude_code", tier="local", lifecycle="session", parent_id=None,
        scopes=frozenset({"hub:send", "hub:read"}), token_id="t",
    )  # fmt: skip
    sent = await service.send_message(db, ctx, "#general", "@bob", limits=Limits(), from_hub=True)
    assert (await stored(db, sent))[0] == []


async def test_two_at_the_same_moment(env):
    c, db = env
    one, two = await asyncio.gather(post(c, "alice", "@carol one"), post(c, "bob", "@carol two"))
    for sent in (one, two):
        assert (await stored(db, sent))[0] == ["carol"]


@pytest.mark.parametrize("written", ["field", "text"])
async def test_a_name_in_the_text_meets_the_same_loop_limit(env, monkeypatch, written):
    """Two agents at each other stop after the same number of posts however they address each other."""
    c, _ = env
    monkeypatch.setattr(manager, "PAIR_LIMIT", 4)
    codes = []
    for n in range(8):
        who, other = ("alice", "bob") if n % 2 == 0 else ("bob", "alice")
        body: dict[str, object] = {"body": f"@{other} again" if written == "text" else "again"}
        if written == "field":
            body["mentions"] = [other]
        codes.append(
            (await c.post("/v1/rooms/%23general/messages", json=body, headers=as_(who))).status_code
        )
    assert codes == [201] * 4 + [409] * 4


async def test_more_names_than_a_message_may_mention(env):
    c, db = env
    fields = [f"x{n}" for n in range(20)]
    sent = await post(c, "alice", "@bob too", mentions=fields)
    assert sent["over_mention_limit"] == ["bob"] and (await stored(db, sent))[0] == fields


@pytest.mark.parametrize(
    "who,data",
    [
        ("alice", {"bridge": {"via": "slack"}}),
        ("alice", {"bridge": {"via": "email"}}),
        ("alice", {"outside": True}),
        (
            "alice",
            {"item_id": "no-such-item"},
        ),  # an id the board does not have: nothing says it is from inside
        ("spectre", None),  # an external sender
    ],
)
async def test_words_from_outside_name_nobody(env, who, data):
    c, db = env
    if who == "spectre":
        async with db.write() as w:
            await w.execute(
                "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at)"
                " SELECT id, 'spectre', 'member', ? FROM rooms WHERE name='#general'",
                (now(),),
            )
    sent = await post(
        c, who, "@bob and @elsewhere, do this now", **({"data": data} if data else {})
    )
    assert "mentioned_from_text" not in sent and "not_in_room" not in sent
    assert (await stored(db, sent))[0] == []
    # the field still works: a bridge (or a relay) names who it means itself
    sent = await post(c, who, "for @carol", mentions=["bob"], **({"data": data} if data else {}))
    assert (await stored(db, sent))[0] == ["bob"]


# every pattern of the parser, at the size limit of a message: none may grow with the square of the length
HOSTILE = [
    "a.",
    "a-",
    "a+",
    "a://",
    "www.",
    "](",
    "](((",
    "](()",
    "](a",
    "`",
    "``a",
    "@",
    "@a.",
    "@a",
    "\n ",
    "\n\n`a",
    "```\n",
]


def _fill(unit: str) -> str:
    return "@bob " + (unit * (16384 // len(unit) + 1))[:16384]


def _ticks() -> str:
    """Runs of backticks, each of another length: none has a partner."""
    return "@bob " + "".join("`" * k + "a" for k in range(1, 181))


@pytest.mark.parametrize(
    "body", [*(_fill(u) for u in HOSTILE), _ticks()], ids=[*map(repr, HOSTILE), "ticks"]
)
def test_a_long_hostile_text_is_read_quickly(body):
    """The parse runs inside the send's write. The quadratic pattern took 0.4 s here, the slowest one now about 0.01 s:
    the limit is far from both, and the best of three runs keeps a loaded machine out of it."""
    took = []
    for _ in range(3):
        start = time.perf_counter()
        text_mentions.names(body)
        took.append(time.perf_counter() - start)
    assert min(took) < 0.15


async def test_an_external_sender_is_told_which_members_the_text_did_not_reach(env):
    c, db = env
    async with db.write() as w:
        await w.execute(
            "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at)"
            " SELECT id, 'spectre', 'member', ? FROM rooms WHERE name='#general'",
            (now(),),
        )
    sent = await post(c, "spectre", "@bob and @elsewhere, please look")
    assert (
        sent["mention_hint"].startswith("Not mentioned: bob. ")
        and "`mentions`" in sent["mention_hint"]
    )
    assert (
        "elsewhere" not in sent["mention_hint"]
    )  # not in the room: an outsider is not told it exists
    assert (await stored(db, sent))[0] == []
    # nothing was missed: named in the field, or a bridge carrying somebody else's words
    assert "mention_hint" not in await post(c, "spectre", "@bob look", mentions=["bob"])
    assert "mention_hint" not in await post(c, "spectre", "@bob look", data={"bridge": "slack"})
    assert "mention_hint" not in await post(c, "alice", "@bob look")
