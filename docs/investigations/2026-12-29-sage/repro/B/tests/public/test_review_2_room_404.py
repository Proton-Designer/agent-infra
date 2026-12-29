"""Reviewer 2, item 8: the one failure Duet has on 27 Dec is get_history -> '404: room not found'. Which addresses give that, and does send agree?"""

from hub.agents import personas
from tests.public.test_oauth import rig
from tests.public.test_repro_B_connector import call, door, local, on

__all__ = ["on", "rig"]


async def test_room_not_found_table(rig, on):
    db = rig.hub.db
    did, tok = await door(rig, "claude_app")
    await personas.create(db, "ayman", "duet-persona", did)
    hdr = await local(rig)
    mine = (await rig.private.post("/v1/rooms", json={"name": "tenure-duet", "kind": "group", "members": ["duet-persona"]}, headers=hdr)).json()
    other = (await rig.private.post("/v1/rooms", json={"name": "secret", "kind": "group", "members": []}, headers=hdr)).json()
    await rig.private.post("/v1/dm/duet-persona/messages", json={"body": "hi"}, headers=hdr)
    dm = (await db.fetchone("SELECT id FROM rooms WHERE kind='dm' AND id LIKE '%duet-persona%'"))["id"]
    a, b = dm.split(":")[1:]
    print("ROOM404 dm id:", dm, "| room id:", mine["id"], "| secret:", other["id"][:6])
    for label, room in {
        "its room by name": "tenure-duet", "with #": "#tenure-duet", "other case": "Tenure-Duet", "with a space": "tenure duet",
        "its DM by id": dm, "DM id, names swapped": f"dm:{b}:{a}", "DM by the other agent's name": "tenure", "dm:tenure": "dm:tenure",
        "a room it is not in": "secret", "a task or message id": "01MB07JGT0WTCB2Y93PEBQ83S4",
    }.items():
        e1, h, _ = await call(rig, tok, "get_history", room=room, persona="duet-persona")
        e2, s, _ = await call(rig, tok, "send", room=room, text="result", persona="duet-persona")
        print(f"ROOM404 {label:30} history: {str(h)[:75] if e1 else 'ok':75} | send: {str(s)[:110] if e2 else 'ok'}")
    e, h, _ = await call(rig, tok, "get_history", room="tenure-duet")
    print("ROOM404 its room, persona left out     history:", str(h)[:120])
