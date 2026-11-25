# Brain structure standard (how the Brain is organised and linked)

Owner: the hub lead, approved by Ayman 2026-11-23. The librarian maintains it; the console graph draws it. When this file and a
convention note in Drive disagree, raise it with the lead; do not silently pick one.

## Why

A pile of notes with few links is a filing cabinet, not a brain. The Brain should have a visible shape: a few big **domain hubs**,
**subdomain hubs** under them, **concept and entity hubs** where several notes share an idea, a person or a company, and only then
the individual notes, with **cross-links** wherever two notes genuinely relate (also across domains). Every node should be reachable
in a few hops from its domain hub, and every link should be one a person would agree is real.

## The four layers

| Layer | What it is | Drive form | How it links |
|---|---|---|---|
| 1. Domain hub | One per top folder (Business, Build, Network, Personal, ...) | note `<Domain> - Index`, `type: area`, in the domain folder | links to its subdomain hubs (body list) |
| 2. Subdomain hub | One per real sub-area (e.g. Business Advisory Playbook) | note `<Subdomain> - Index`, `type: area`, `relations: part_of: "[[<Domain> - Index]]"` | body: grouped list of its notes, one line each: `[[Note]] - what it is` |
| 3. Concept / entity hub | A framework, theme, person or company that **3 or more** notes share (e.g. "Offer design", "Sabri Suby") | `type: concept` / `person` / `company`, `relations: part_of: "[[<Subdomain> - Index]]"` (or the domain index if it spans subdomains) | body: what it is (2-4 lines) + the notes that use it, each with a one-line reason |
| 4. Note | The actual content | unchanged file | links come from the hubs above; direct note-to-note links only when compelling (see below) |

Hubs are real notes, so the structure exists in the data (search, agents, any client), not only in the picture.

## Top-level domains (TASK-163, Ayman 2026-11-24)

| Folder (under Atlas) | Domain(s) | Notes |
|---|---|---|
| Business, Build, Inbox, Projects, Research | `business`, `build`, `inbox`, `projects`, `research` | as before |
| **Network** | `network/people`, `network/organizations` | **People and Organizations live here.** One note per person and one per organization (`type: person` / `company`), linked from the other notes that mention them (use `[[Name]]`; 3 or more notes sharing one makes it a concept/entity hub, below). A single grant `brain:read:network` covers both. |
| **Personal** | `personal`, `personal/...` | Personal notes. **Personal/Deen** (the Deen Knowledge Library) is a sub-area of Personal: domain `personal/deen`. |

**Deen is restricted, and stays restricted at its new path.** A reader holding `brain:read:personal` does NOT see `personal/deen`:
the Brain's access filter (`brain/mcp/access.py`, `RESTRICTED`) denies it unless the caller holds an explicit grant at or below
it (`brain:read:personal/deen`; the old `brain:read:deen` is still accepted as an alias). The hub grants it only to the agent ids in
`HUB_BRAIN_DEEN_AGENTS` (prod: Spectre and the claude.ai connector). `brain:admin`, owner and local-tier agents with plain
`brain:read` (the librarian, the console) keep full read.

## Linking rules (precision over recall)

- A link must answer "why would someone reading A want B?" in one line. If you cannot write that line, do not link.
- Concept/entity hub only when 3+ notes share it. Fewer: a direct cross-link or nothing.
- Each note ends up in exactly ONE subdomain hub (its home) and in 0-4 concept/entity hubs. More than 4 means the concepts are
  too broad: merge or split them.
- Cross-domain links are welcome when real (a Deen principle that shapes a business decision; Deen notes stay readable only by those holding the Deen grant): put them in a concept hub that
  `part_of` the more general domain, or as a direct link.
- Candidates: titles, tags, `search_notes` (hybrid: keyword + semantic), the Brain's similarity suggestions, and your own reading
  of the notes. Never link from similarity alone.
- Do not create hubs for one-off words, generic terms ("business", "strategy") or the creator of every note in a folder.

## Editing the imported libraries (Business Advisory Playbook, Deen Knowledge Library)

These were imported from Spectre's Drive; Spectre asked that their files not be rewritten. Ayman decided (2026-11-23) that the
librarian links them, so:
- **Phase A (default): do not touch their files.** All structure lives in NEW hub notes (layers 1-3) that you own. This already gives
  the graph its shape and every note its home and concepts.
- **Phase B (only after the lead confirms Phase A looks right in the graph):** add `summary:` (and `tags`) to their frontmatter, body
  unchanged, using the normal edit procedure. Direct note-to-note links in bodies stay out of these two libraries.

## How the pass runs

1. **Survey, then propose.** Read the subdomain's notes (titles, summaries, and the notes themselves via `read_note`/Drive). Write a
   proposal note `Atlas/_Agents/Librarian/librarian-structure-proposal-<subdomain>.md`: the hub tree (domain -> subdomain -> concept/entity
   hubs), which notes go where, and the planned cross-links with their one-line reasons. DM `lead` the title. Wait for the lead's go
   (or Ayman's owner_verified message) before writing hubs.
2. **Pilot.** Write the subdomain hub and up to 3 concept hubs for the first ~10 notes. DM `lead`; the lead checks the graph.
3. **Batches of 10 notes.** After each batch update your state note (last note done, hubs created) so a restart resumes cleanly.
4. **Log every write** in `Atlas/_Agents/Librarian/librarian-linking-log.md`: date, note created/edited, Drive id(s), why. Nothing is ever
   deleted to "undo": the log is how a change is reviewed and reversed.
5. **Report** at the end of each subdomain: hubs created, notes placed, cross-links added, notes left unplaced and why.

## What the graph does with this (console Brain tab)

Domain and subdomain hubs are the big central nodes; notes cluster around their home hub; concept hubs sit between the notes they
connect; cross-domain links are drawn longer and fainter so domains stay readable. Domains start close together and push apart only as
they grow. If a hub note does not exist yet, the graph draws a virtual hub for the folder so the shape is visible from day one.
