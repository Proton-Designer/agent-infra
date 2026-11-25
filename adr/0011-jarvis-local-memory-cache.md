# ADR 0011: Jarvis's memory is cached locally, only that folder, only on Ayman's devices

Status: accepted (Ayman, 2026-11-24). Amends ADR 0001 (pointers only).

## Context
Jarvis's memory (core, learned, playbooks, journal, scorecard) lived in a local git repo on the Mac mini only: it broke ADR 0009 (durability) and could not be shared with the MacBook or later devices.

## Decision
- **Source of truth is Drive**: `Atlas/_Agents/Jarvis/{Jarvis.md, Memory/, Journal/}` as markdown notes (`type: agent-memory`, `part_of [[Jarvis]]`).
- **A local copy exists** at `~/Jarvis/memory` on each of Ayman's devices, for ONLY that folder. It is a cache: deleting it and running the sync recreates it identically. It keeps its git history on the writer.
- **Not a Brain cache**: nothing is fed to Neo4j beyond the usual pointers; the indexer indexes the folder like any other.
- **One writer** (Jarvis on the mini), other devices read-only (`JARVIS_MEMORY_ROLE=reader`) and send notes over the hub.
- Creation of new notes needs a user credential (service accounts have no quota): `drive.file` only, off until Ayman signs in; until then new notes queue in `~/Jarvis/memory/.pending-create/` and are surfaced.

## Consequences
Pointers-only still holds for the Brain; this is a deliberate, narrow exception for an agent's own working memory. Journals are one Drive note per month (a section per day) to keep note creation rare.
