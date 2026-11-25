"""Background services: programs (not AI agents) that hold a hub identity only so the hub knows who is calling.

They index the Brain, ring terminals, launch sessions, run checks and post alerts. The console shows them apart from
the AI agents, and they are kept out of the shared channels except where they actually post.
"""

from __future__ import annotations

SERVICE_IDS = frozenset(
    {"system", "brain-svc", "brain-indexer", "console-brain", "selftest", "redteam"}
)
SERVICE_PREFIXES = ("node-", "launcher-", "hub-node")
# TASK-186: senders whose posts are automatic (the hub's own notices, the daily self-test, the indexer). They never count as unread
# and never light a badge: only real agent and person messages do. One SQL fragment so every unread count agrees; `col` is the
# sender column (`m.sender_id`, `x.sender_id`, ...).
AUTOMATIC_SENDERS = ("system", "selftest", "brain-indexer")


def not_automatic(col: str) -> str:
    return f"{col} NOT IN ({', '.join(repr(s) for s in AUTOMATIC_SENDERS)})"


# the only system channels a service is a member of: where it posts
SERVICE_CHANNELS: dict[str, tuple[str, ...]] = {
    "system": (
        "#general",
        "#announcements",
        "#ops",
        "#work-queue",
        "#selftest",
        "#brain-updates",
        "#brain-inbox",
    ),
    "selftest": (
        "#ops",
        "#selftest",
    ),  # the daily summary, and the hidden room of its task round trip (TASK-186)
}


def is_service(agent_id: str) -> bool:
    return agent_id in SERVICE_IDS or agent_id.startswith(SERVICE_PREFIXES)


# one line each, shown on the Security page's "Background services" table
SERVICE_ABOUT: dict[str, str] = {
    "system": "The hub itself: posts alerts to #ops and announcements.",
    "brain-svc": "The Brain search server: checks each agent's token and which domains it may see.",
    "brain-indexer": "Reads Atlas in Drive and rebuilds the Brain graph and search index.",
    "console-brain": "The dashboard's key for reading the Brain (Brain tab graph and search).",
    "selftest": "Daily self-test: checks messaging, wakes, Brain and the public endpoint; posts PASS/FAIL to #ops.",
    "redteam": "Security tester: sends the librarian fake orders to confirm they are refused.",
    "node-": "Doorbell ringer for this machine: wakes local agents when a message arrives.",
    "launcher-": "Starts an agent's terminal session on this machine when it is needed.",
    "hub-node": "Doorbell ringer for this machine: wakes local agents when a message arrives.",
}


def about(agent_id: str) -> str:
    if agent_id in SERVICE_ABOUT:
        return SERVICE_ABOUT[agent_id]
    for prefix, text in SERVICE_ABOUT.items():
        if prefix.endswith("-") and agent_id.startswith(prefix):
            return text
    return SERVICE_ABOUT["hub-node"] if agent_id.startswith("hub-node") else ""
