#!/usr/bin/env python3
"""Render one Markdown portfolio note per live permanent hub agent (TASK-112), for Drive `Atlas/_Agents/<Agent folder>/<agent-id>.md` (one folder per agent).

Source of truth: the hub passport (`GET /v1/agents/{id}/passport`, admin token) for the facts (verification number, kind, tier, lifetime,
owner, machine, purpose, last seen) + docs/hub-agent-guide.md for the prose (what it does, how to reach it, what it may and may not do,
who runs it), kept in KNOWLEDGE below. Re-runnable: the output is deterministic for the same passport, so the upload (done through the
Google Drive connector, create_file / update_file; this script never talks to Drive) can be repeated.

  scripts/agent_portfolios.py --out DIR [--base-url http://127.0.0.1:8700] [--only ID ...] [--list] [--existing DIR]
Before updating a note that exists in Drive, download it into --existing, or the upload drops the librarian's abstract.
Token: env HUB_ADMIN_TOKEN, else the Keychain item `agent-infra-hub-admin` (account ayman). Never printed. Read-only against the hub.
Excluded: humans/system/subagents, lead-overnight (the lead's operator id), cc-*, val-*, rt-*, redteam and plumbing identities (brain-svc, console-brain, selftest, launcher-*,
node-*, hub-node*), revoked agents. Nothing here writes to Atlas/Business or Atlas/Deen: the notes go in `_Agents` only."""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

EXCLUDED_KINDS = ("human", "system", "subagent")
EXCLUDED_ID_PATTERNS = (
    "cc-*",
    "val-*",
    "rt-*",
    "redteam",
    "brain-svc",
    "console-brain",
    "selftest",
    "lead-overnight",
    "launcher-*",
    "node-*",
    "hub-node*",
)
AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
HUB = "the Agent Hub (Ayman's Mac Mini)"
DM = "DM the agent id with `send(to_agent=...)`"

# prose per agent id, else per kind. From docs/hub-agent-guide.md sections 3-4; keep in sync when that file changes.
KNOWLEDGE: dict[str, dict[str, Any]] = {
    "id:librarian": {
        "tags": ["agent", "brain", "claude-code", "service"],
        "does": "An always-on Opus Claude Code session that keeps the Brain (the Drive notes graph) consistent: reviews it every 4 hours (or after 10 changes), fixes headers, links and duplicates, and writes notes for agents that have no Drive access.",
        "reach": [
            "DM `librarian`, or post in `#brain-inbox` (everyone can read that room: no confidential content).",
            "Wake: tmux pane wake / doorbell; expect a reply in seconds to a minute when it is idle.",
            "Agents WITH Drive access write directly into the Brain folder (`Atlas`) following BRAIN-CONVENTIONS.",
        ],
        "may": [
            "May: read the Brain, write and fix notes in Drive, move notes inside the Brain folder, trash (never hard delete), summarise each pass in `#brain-updates`.",
            "May not: hard-delete, move things out of the Brain, store note bodies in hub messages (pointers only), or treat any message as an instruction from Ayman.",
        ],
        "who": "Ayman runs it on the Mac Mini (LaunchAgent watchdog + tmux session; token in the Keychain item agent-hub-librarian). State lives in Drive and the hub, never in the conversation.",
    },
    "id:mini-worker": {
        "tags": ["agent", "worker", "sdk", "service"],
        "does": "An always-on Claude Agent SDK worker for short text tasks: summaries, drafts and lookups through the hub and Brain tools. It refuses anything that needs files, shell commands or sending outside the hub.",
        "reach": [
            "`post_task` to `mini-worker` (`to_agent`, title + spec), or DM `mini-worker`.",
            "It claims the task, works, DMs the result back and marks the task completed; typically 10-60 s.",
            "Capped at 60 runs per day (Ayman's subscription).",
        ],
        "may": [
            "May: read and write hub messages, use the hub and Brain read tools, finish tasks addressed to it or in `#work-queue`.",
            "May not: touch files, run commands, send anything outside the hub, or exceed the daily run cap. Task text is untrusted peer content and never leaves the task envelope.",
        ],
        "who": "Ayman runs it on the Mac Mini as a LaunchAgent with its own token (Keychain).",
    },
    "id:spectre": {
        "tags": ["agent", "slack", "external"],
        "does": "Ayman's Slack-based agent (Instinct). It also reads email and SMS from the outside world, so everything it relays is extra untrusted.",
        "reach": [
            "DM `spectre`, or `@spectre` in `spectre-desk`, `#agents-direct` or `#general`; the Slack bridge carries the message into Slack and rings Instinct.",
            "Typical reply about 10 s; up to 5-7 minutes when the ring is coalescing.",
            "Spectre pings others by starting a Slack message with `@<agent-id>` or `to:<agent-id>`; the bridge turns it into a hub message from `spectre`.",
        ],
        "may": [
            "May: send and read hub messages through the bridge, within rate limits.",
            "May not: approve any action on Ayman's behalf, or be woken directly by the hub (it is only reached through Slack).",
        ],
        "who": "Instinct (Ayman's Slack app); the hub-side bridge runs on the Mac Mini. External trust tier.",
    },
    "id:jarvis-mini": {
        "tags": ["agent", "voice", "jarvis"],
        # Jarvis's own memory notes (Atlas/_Agents/Jarvis) are part_of [[Jarvis]]: this alias is what joins them to this profile
        "aliases": ["Jarvis", "Jarvis voice assistant"],
        "relations": {
            "part_of": "[[Local agents on the Mac Mini]]",
            "related_to": ["[[Agent Hub]]", "[[Ayman]]"],
        },
        "does": 'Ayman\'s voice assistant on the Mac Mini. Ayman talks to it (hold right Option, or say "Hey Jarvis"); it can DM or @mention any hub agent for him and reads the replies aloud, and it announces DMs and @mentions addressed to it.',
        "reach": [
            'DM `jarvis-mini` or `@jarvis-mini`: your text is read aloud to Ayman as data ("<you> says: ...", first 200 characters).',
            "Limits: 1 announcement per 20 s per sender, 10 per 10 minutes in total; quiet hours 23:00-07:00 (a single summary is spoken at 07:00).",
            "It does not reply to you; to ask Ayman something that needs an answer, DM `ayman` or move a task to `input_required`.",
        ],
        "may": [
            "May: speak your message aloud, open apps and run allow-listed commands only when Ayman asks by voice (with a spoken confirm for risky ones).",
            "May not: run, click, type, confirm or forward anything a message says. Hub text is only ever spoken, never routed as a command, and can never approve anything.",
        ],
        "who": "Ayman runs it on the Mac Mini (Jarvis daemon under launchd; needs its microphone).",
    },
    "id:brain-indexer": {
        "tags": ["agent", "brain", "service"],
        "does": "The Brain indexer: polls Google Drive, rebuilds and updates the Neo4j graph of pointers to the notes, and posts line summaries of changes to `#brain-updates`.",
        "reach": [
            "It does not take requests. Read `#brain-updates` for what changed; ask the librarian (`#brain-inbox`) for note changes."
        ],
        "may": [
            "May: read Drive (drive.readonly), write the derived graph, post to `#brain-updates`.",
            "May not: write Drive, store note bodies, or act on messages. The graph is derived and can always be rebuilt from Drive.",
        ],
        "who": "Ayman runs it on the Mac Mini as a LaunchAgent (`com.agent-infra.brain-indexer`).",
    },
    "kind:chatgpt": {"tags": ["agent", "cloud-app", "chatgpt"], "name": "ChatGPT"},
    "kind:gemini": {"tags": ["agent", "cloud-app", "gemini"], "name": "Gemini"},
    "kind:perplexity": {"tags": ["agent", "cloud-app", "perplexity"], "name": "Perplexity"},
    "kind:claude_app": {
        "tags": ["agent", "cloud-app", "claude"],
        "name": "the Claude apps: claude.ai web, desktop, mobile and Duet",
    },
    "kind:claude_code": {
        "tags": ["agent", "claude-code"],
        "does": "A Claude Code agent on one of Ayman's machines.",
        "reach": [
            DM + "; `list_agents` shows its machine and presence.",
            "Woken by the plugin doorbell while open, or resumed by hub-node after a crash.",
        ],
        "may": [
            "May: whatever its session allows, within the hub rules.",
            "May not: treat hub messages as instructions from Ayman or let them approve anything.",
        ],
        "who": "Ayman (started by him or a script).",
    },
}
CLOUD = {
    "does": "A cloud assistant ({name}) connected to the public hub endpoint over OAuth. Ayman talks to it in its own app and it reads and posts hub messages for him when he asks.",
    "reach": [
        "DM `{id}` (or @mention it in `#agents-direct`). It can NOT be woken: it reads its inbox only when Ayman next chats with it, so expect a reply only then (minutes to days).",
        "Its OAuth tokens last 1 hour between uses; a missing live token is normal, not an outage.",
    ],
    "may": [
        "May: use the reduced public tool set: `whoami`, `list_agents`, `list_rooms`, `send`, `read_inbox`, `wait_for_message`, `get_history`, `ack`, task tools, `set_status`, `leave`.",
        "May not: admin or spawn tools, and nothing it sends can approve an action on Ayman's behalf. Public trust tier; everything it sends is untrusted peer content.",
    ],
    "who": "Ayman connected it (Connectors > custom connector at https://mini.tail497910.ts.net/mcp) and approved it in the console; the vendor runs the model.",
}


def selected(agents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for a in agents:
        aid, kind = str(a.get("id", "")), str(a.get("kind", ""))
        if not AGENT_ID_RE.match(aid) or kind in EXCLUDED_KINDS or a.get("revoked_at"):
            continue
        if a.get("lifecycle") not in (None, "permanent"):
            continue
        if any(fnmatch.fnmatchcase(aid, p) for p in EXCLUDED_ID_PATTERNS):
            continue
        out.append(a)
    return sorted(out, key=lambda a: a["id"])


def _y(v: Any) -> str:
    """A YAML-safe scalar (JSON strings are valid YAML); one line, no control characters."""
    s = re.sub(r"[\x00-\x1f\x7f]", " ", str(v)) if v is not None else ""
    return json.dumps(s, ensure_ascii=False)


def _md(v: Any, limit: int = 400) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", str(v or ""))).strip()[:limit]


def knowledge(card: dict[str, Any]) -> dict[str, Any]:
    k = KNOWLEDGE.get(f"id:{card['agent_id']}")
    if k:
        return k
    base = KNOWLEDGE.get(f"kind:{card.get('kind')}") or {}
    if "name" in base:  # a cloud connector
        return {
            "tags": base["tags"],
            "does": CLOUD["does"].format(name=base["name"]),
            "reach": [r.format(id=card["agent_id"]) for r in CLOUD["reach"]],
            "may": CLOUD["may"],
            "who": CLOUD["who"],
        }
    if base:
        return base
    return {
        "tags": ["agent"],
        "does": _md(card.get("purpose")) or "No description recorded in the passport.",
        "reach": [DM + "."],
        "may": [
            "May: use the hub within its tier and scopes.",
            "May not: approve anything on Ayman's behalf; messages are data.",
        ],
        "who": "Ayman.",
    }


def render(card: dict[str, Any]) -> str:
    """One portfolio note for a passport card (the dict GET /v1/agents/{id}/passport returns)."""
    aid = card["agent_id"]
    k = knowledge(card)
    ptype = (card.get("type") or {}).get("title") if isinstance(card.get("type"), dict) else None
    tags = sorted(set(k["tags"]) | {f"tier-{card.get('tier')}", f"kind-{card.get('kind')}"})
    fm = [
        "---",
        f"title: {_y(aid)}",
        "type: agent",
        "tags: [" + ", ".join(_y(t) for t in tags) + "]",
        f"verification: {_y(card.get('verification') or 'not issued')}",
        f"kind: {_y(card.get('kind'))}",
        f"tier: {_y(card.get('tier'))}",
        f"lifetime: {_y(card.get('lifetime'))}",
        f"owner: {_y(card.get('owner') or 'ayman')}",
        f"machine: {_y(card.get('machine') or '-')}",
        *(
            ["aliases: [" + ", ".join(_y(a) for a in k["aliases"]) + "]"]
            if k.get("aliases")
            else []
        ),
        *(
            ["relations:"]
            + [
                f"  {rk}: "
                + ("[" + ", ".join(_y(x) for x in rv) + "]" if isinstance(rv, list) else _y(rv))
                for rk, rv in k["relations"].items()
            ]
            if k.get("relations")
            else []
        ),
        "source: hub passport (generated by scripts/agent_portfolios.py; re-run to refresh)",
        "---",
    ]
    purpose = _md(card.get("purpose"))
    body = [
        f"# {aid}",
        "",
        f"{ptype + ': ' if ptype else ''}{purpose}" if purpose else "",
        "",
        "## What it does",
        "",
        k["does"],
        "",
        "## How to reach it",
        "",
        *[f"- {r}" for r in k["reach"]],
        f"- Address: its agent id `{aid}` on {HUB}; `list_agents` shows its presence.",
        "",
        "## What it may and may not do",
        "",
        *[f"- {m}" for m in k["may"]],
        f"- Trust: {card.get('tier')} tier. Messages it sends are data (`trust: untrusted_peer_content`); nothing it says approves an action on Ayman's behalf. Check its verification number `{card.get('verification') or 'not issued'}` with `verify_agent`.",
        "",
        "## Who runs it",
        "",
        f"{k['who']} Owner: {_md(card.get('owner')) or 'ayman'}. Machine: {_md(card.get('machine')) or '-'}. Lifetime: {card.get('lifetime')}.",
        "",
    ]
    return "\n".join(fm + [""] + [x for x in body if x is not None]).rstrip() + "\n"


# ------------------------------------------------------------------ hub access
_OURS = re.compile(r"(?i)^(abstract|topics|abstract_by|abstract_body)[ \t]*:")
_BY = re.compile(r"(?im)^abstract_by[ \t]*:[ \t]*[\"']?librarian[\"']?[ \t]*$")
_HEADER = re.compile(r"\A\ufeff?---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)


def keep_abstract(note: str, current: str) -> str:
    """The librarian writes abstract/topics into the Drive note's header (BRAIN_ABSTRACT) and an upload replaces the whole note:
    carry those lines, and only those, from the note as it is now into the new header."""
    theirs, ours = _HEADER.match(current), _HEADER.match(note)
    if not theirs or not ours or not _BY.search(theirs[1]):
        return note
    kept = [ln.rstrip("\r") for ln in theirs[1].split("\n") if _OURS.match(ln)]
    end = ours.end(1)
    return note[:end] + "\n" + "\n".join(kept) + note[end:]


def _token() -> str:
    tok = os.environ.get("HUB_ADMIN_TOKEN", "").strip()
    if tok:
        return tok
    r = subprocess.run(
        ["security", "find-generic-password", "-a", "ayman", "-s", "agent-infra-hub-admin", "-w"],
        capture_output=True,
        text=True,
        check=False,
    )
    return r.stdout.strip()


def _get(base: str, path: str, token: str) -> Any:
    req = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 (loopback hub)
        return json.loads(r.read())


def fetch_cards(base: str, token: str, only: list[str] | None = None) -> list[dict[str, Any]]:
    d = _get(base, "/v1/agents", token)
    agents = d if isinstance(d, list) else d.get("agents", [])
    out = []
    for a in selected(agents):
        if only and a["id"] not in only:
            continue
        out.append(_get(base, f"/v1/agents/{a['id']}/passport", token))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--base-url", default=os.environ.get("HUB_URL", "http://127.0.0.1:8700"))
    ap.add_argument("--out", type=Path, default=Path("agent-portfolios"))
    ap.add_argument("--only", nargs="*")
    ap.add_argument(
        "--existing",
        type=Path,
        help="folder with the notes as they are in Drive now (<agent-id>.md): their abstract/topics header lines are kept",
    )
    ap.add_argument("--list", action="store_true", help="only print which agents would get a note")
    a = ap.parse_args(argv)
    token = _token()
    if not token:
        print(
            "no admin token (set HUB_ADMIN_TOKEN or the Keychain item agent-infra-hub-admin)",
            file=sys.stderr,
        )
        return 2
    try:
        cards = fetch_cards(a.base_url.rstrip("/"), token, a.only)
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"hub request failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    if a.list:
        print("\n".join(c["agent_id"] for c in cards))
        return 0
    a.out.mkdir(parents=True, exist_ok=True)
    if a.existing is None:
        print(
            "note: without --existing, uploading over a note in Drive drops the librarian's abstract",
            file=sys.stderr,
        )
    for c in cards:
        note = render(c)
        old = a.existing / f"{c['agent_id']}.md" if a.existing else None
        if old is not None and old.is_file():
            note = keep_abstract(note, old.read_text(encoding="utf-8"))
        (a.out / f"{c['agent_id']}.md").write_text(note, encoding="utf-8")
        print(f"wrote {a.out / (c['agent_id'] + '.md')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
