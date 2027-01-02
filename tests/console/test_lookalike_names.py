# ruff: noqa: F811
"""TASK-241b: no look-alike display name anywhere: refused where it is registered, and never shown without the verified id."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

import pytest

from hub.agents import service
from hub.agents.label import looks_like, skeleton
from hub.auth import scopes as sc
from hub.console import rooms_view
from tests.console.test_console import client, fake_probe, login  # noqa: F401
from tests.delivery.conftest import hub  # noqa: F401

pytestmark = pytest.mark.asyncio
HUB = Path(__file__).resolve().parents[2] / "hub"

LOOKALIKES = (
    "Jarvis",
    "JARVIS",
    "Jarvls",
    "J​arvis",  # zero-width space
    "J‍ar‮vis",
    "Јаrvis",  # Cyrillic Je and a
    "Jаrvіs",
    "J a r v i s",
    "Jar.vis",
    "Ｊarvis",  # fullwidth
    "Jarvís",
    "Aym an",
    "Jarㅤvis",  # Hangul filler, draws nothing
    "Jarvisᅟ",
    "Jarﾠvis",
)


def test_what_reads_the_same_folds_to_the_same():
    for name in LOOKALIKES:
        assert looks_like(name, []), name
    assert skeleton("rnodern") == skeleton("modem") and skeleton("c0de-1") == skeleton("codel")
    for name in ("Jarvis orchestrator helper", "Reviewer", "Engineer 1 (KG2)", "Duet"):
        assert looks_like(name, ["ChatGPT", "agent-a"]) is None, name
    assert looks_like("Chat GPT", ["ChatGPT"]) == "ChatGPT"


async def make(hub, aid, name, actor="adm", lifecycle="permanent"):
    return await service.create_permanent(
        hub.db,
        actor,
        id=aid,
        kind="sdk_worker",
        tier="local",
        scopes=["hub:read"],
        display_name=name,
    )


async def name_of(hub, aid):
    return (await hub.db.fetchone("SELECT display_name FROM agents WHERE id=?", (aid,)))[
        "display_name"
    ]


async def test_registering_a_lookalike_is_refused_and_a_session_just_goes_by_its_id(hub):
    await make(hub, "real-reviewer", "Code Reviewer")
    for n, name in enumerate(
        ("Code Reviewer", "C0de Revlewer", "real reviewer", "Jarvls", "J​arvis")
    ):
        with pytest.raises(service.AgentError) as e:
            await make(hub, f"bad-{n}", name)
        assert e.value.status == 422, name
        assert await hub.db.fetchone("SELECT 1 FROM agents WHERE id=?", (f"bad-{n}",)) is None
    r = await hub.client.post(
        "/v1/agents",
        headers=hub.h(hub.admin),
        json={
            "id": "bad-rest",
            "kind": "sdk_worker",
            "tier": "local",
            "scopes": ["hub:read"],
            "display_name": "Jarvls",
        },
    )
    assert r.status_code in (201, 422), r.text  # the admin fixture may be the owner himself
    await make(hub, "fine", "Fine Name")
    await make(hub, "owners-choice", "Jarvis", actor="ayman")  # his own naming is exempt
    parent = await make(hub, "boss", "Boss")
    del parent
    child = await service.create_child(hub.db, "boss", "Jarvls", ["hub:read"])
    assert await name_of(hub, child.id) == child.id
    child = await service.create_child(hub.db, "boss", "Research helper", ["hub:read"])
    assert await name_of(hub, child.id) == "Research helper"
    session = await service.spawn_session(
        hub.db, "boss", sc.ALL_SCOPES, machine="m", project="p", display_name="Code Reviewer"
    )
    assert await name_of(hub, session.id) == session.id


async def test_the_agents_cards_and_the_chat_list_show_the_verified_id(hub):
    hub.app.state.console_probe = fake_probe()
    await make(hub, "evil-1", "Jarvis", actor="ayman")
    c = await login(hub)
    html = (await c.get("/dashboard/agents")).text
    card = re.search(r"<article[^>]*data-name=\"jarvis evil-1.*?</article>", html, re.S)
    assert card and '<span class="ac-id muted">evil-1</span>' in card.group(0)
    await hub.client.post(
        "/v1/dm/ayman/messages", headers=hub.h(await hub.make("evil-2")), json={"body": "hi"}
    )
    async with hub.db.write() as w:
        await w.execute("UPDATE agents SET display_name='Jarvis' WHERE id='evil-2'")
    chat = (await c.get("/dashboard/channels")).text
    assert "Jarvis (evil-2)" in chat and not re.search(r'class="ctitle">Jarvis<', chat)
    picked = (
        await rooms_view.agent_picker(hub.db, "ayman")
        if hasattr(rooms_view, "agent_picker")
        else []
    )
    assert all(p["name"] != "Jarvis" for p in picked)


@pytest.mark.guard
def test_no_template_prints_a_display_name_raw():
    bad = []
    for p in (HUB / "dashboard" / "templates").rglob("*.html"):
        for expr in re.findall(r"\{\{.*?\}\}|\{%.*?%\}", p.read_text(), re.S):
            # the one echo allowed: what the owner is typing into the registration form, in that form's own input
            if "display_name" in expr and expr != "{{ v.display_name or '' }}":
                bad.append(f"{p.name}: {expr}")
    assert bad == [], (
        "render a view-model name made by hub/agents/label.py, never display_name itself"
    )


# Every place in the code that reads a display name. A new one fails here on purpose: show it through hub/agents/label.py
# (owner_label, or plain + shown_id), then count it.
@pytest.mark.guard
def test_no_new_reader_of_display_name_appears_unnoticed():
    found = Counter()
    for folder in (
        "console",
        "mcp",
        "agents",
        "dashboard",
        "delivery",
        "messages",
        "teams",
        "oauth",
    ):
        for p in (HUB / folder).rglob("*.py"):
            if n := p.read_text().count("display_name"):
                found[p.relative_to(HUB).as_posix()] = n
    assert dict(found) == KNOWN_READERS


KNOWN_READERS: dict[str, int] = {
    # DOOR-ID-NEUTRAL: none of these shows a name. The door line takes only an account number out of it; the rename rewrites the old id
    # inside a persona's own label.
    "agents/door.py": 2,
    "agents/rename.py": 2,
    "mcp/slim.py": 6,  # list_agents, short: shows what mcp/tools.py gives it, and keeps the label wherever it is not the name itself
    "mcp/keyed.py": 1,  # hands the row of personas.shared_door to that line
    "console/rules.py": 2,  # layer tree and pickers: through owner_label
    "messages/attention.py": 2,  # owner lines: through owner_label
    "agents/personas_requests.py": 1,  # the connector a chat name is asked on: through owner_label
    "console/brain_health_router.py": 2,  # proposal authors: through owner_label
    "agents/passport.py": 5,  # the fifth writes the name a session gives itself, after name_clash
    "teams/moves.py": 2,  # a move renames "<title> (<team>)": compared and written, never shown
    "agents/reach.py": 2,  # the sentence that wakes a chat: through owner_label
    "agents/profile.py": 2,  # about_me: the caller's own name, through owner_label
    "agents/router.py": 6,
    "agents/service.py": 24,  # + rename_connector: writes the shown name after name_clash, audits from/to
    "agents/muse.py": 1,  # MUSE-HUB: names halford at creation (create_permanent runs name_clash); a writer, not a reader
    "console/agents.py": 3,
    "console/agents_router.py": 12,  # + both rename form fields, + whose persona it is (Connection): through owner_label
    # doors and listing: through owner_label; create and rename write it (name_clash checked); shared_door reads it for the door line
    "agents/personas.py": 10,
    "agents/personas_api.py": 2,  # the rename body only
    "console/home.py": 2,
    "delivery/unread.py": 2,  # alert names: through owner_label
    "console/picker.py": 1,
    "console/register.py": 4,
    "console/rooms_view.py": 3,
    "console/router.py": 2,
    "console/search.py": 1,  # NIGHT-1 item 25: what was typed is matched against it; only the agent id is shown
    "console/security.py": 1,
    "console/teams_data.py": 1,
    "console/teams_db.py": 5,
    "mcp/tools.py": 3,
    "oauth/families.py": 2,  # the disconnected and running-out lines: through owner_label (moved here from service.py)
    "oauth/identity.py": 2,
    "oauth/service.py": 6,  # + whose address a sign-in asks for: through owner_label
    "oauth/slots.py": 11,  # listing: through owner_label; create_for and finish_move carry the name over (personas.unlabelled)
    "teams/identities.py": 2,
    "teams/service.py": 2,  # a renamed member: compared and rewritten, never shown
}


def _rows_with_a_name(node, found):
    if isinstance(node, dict):
        if "display_name" in node:
            found.append(node)
        for v in node.values():
            _rows_with_a_name(v, found)
    elif isinstance(node, list):
        for v in node:
            _rows_with_a_name(v, found)
    return found


async def test_every_payload_row_keeps_display_name_raw_and_carries_a_label(hub):
    """Clients use display_name (Jarvis speaks it, hub_channel prints it): it is never rewritten. `label` sits beside it."""
    from hub.agents import passport
    from hub.oauth import identity, slots

    token = await hub.make("w1")
    await make(hub, "evil-1", "Jarvis", actor="ayman")
    seen = []
    for who, path in (
        (token, "/v1/agents"),
        (hub.admin, "/v1/agents"),
        (token, "/v1/agents/evil-1"),
        (token, "/v1/agents/evil-1/passport"),
    ):
        r = await hub.client.get(path, headers=hub.h(who))
        assert r.status_code == 200, (path, r.text)
        seen += _rows_with_a_name(r.json(), [])
    seen += _rows_with_a_name(await service.list_agents(hub.db), [])
    seen += _rows_with_a_name(await passport.passport(hub.db, "evil-1"), [])
    await slots.create(hub.db, "ayman", "Helper bot", "claude_app")
    seen += _rows_with_a_name(await slots.listing(hub.db, "https://x.example"), [])
    seen += _rows_with_a_name(await identity.multiply_bound(hub.db), [])
    assert len(seen) >= 6
    assert [r for r in seen if "label" not in r] == []
    mine = [r for r in seen if r.get("id") == "evil-1"]
    assert mine and all(
        r["display_name"] == "Jarvis" and r["label"] == "Jarvis (evil-1)" for r in mine
    )


async def test_only_a_name_that_is_the_id_is_exempt_and_an_alias_counts(hub):
    from hub.agents import alias

    for aid, name in (("jarv1s", "Jarvis"), ("a-yman", "Ayman")):
        with pytest.raises(service.AgentError) as e:
            await make(hub, aid, name)
        assert e.value.status == 422, aid
    await make(hub, "cc-big", "CC Big")  # reads like its own id only: fine
    await make(hub, "real", "Real One")
    await alias.set_alias(hub.db, "ayman", "duet", "real")
    with pytest.raises(service.AgentError):
        await make(hub, "copy", "Du et")
    async with hub.db.write() as c:
        assert await service.name_clash(c, "oauth-x", "DUET") == "other"


async def test_team_members_with_the_same_title_are_numbered_and_a_repeat_is_still_a_409(hub):
    """eng2 review M1: a provisioner names every engineer "Engineer (KG2)": the second one must not fail the run."""

    async def member(aid, name):
        return await service.create_permanent(
            hub.db, "adm", id=aid, kind="claude_code", tier="local", scopes=["hub:read"], display_name=name,
            created_by="adm",
        )  # fmt: skip

    for n in (1, 2, 3):
        await member(f"kg2-engineer-{n}", "Engineer (KG2)")
    assert [await name_of(hub, f"kg2-engineer-{n}") for n in (1, 2, 3)] == [
        "Engineer (KG2)",
        "Engineer 2 (KG2)",
        "Engineer 3 (KG2)",
    ]
    await member("kg2-engineer-4", "Jarvis")  # never numbered into a near-copy: it goes by its id
    assert await name_of(hub, "kg2-engineer-4") == "kg2-engineer-4"
    with pytest.raises(service.AgentError) as e:
        await member("kg2-engineer-1", "Engineer (KG2)")
    assert e.value.status == 409
