---
type: concept            # person | company | project | area | decision | meeting | concept | source | task
title:                   # optional; defaults to the file name
aliases: []
tags: []
summary:                 # one line, <= 300 characters. This is what agents see in search results.
status:                  # e.g. active | done | superseded
visibility:              # leave empty, or `private` = never indexed (no graph node, title or summary)
owner:                   # "[[Person]]"
relations:               # whitelisted keys: part_of, works_with, works_at, owns, depends_on, decided_in, about, related_to, superseded_by
  part_of:
  related_to: []
  superseded_by:         # when this note is replaced: "[[New Note]]" (and set status: superseded)
created: YYYY-MM-DD
---

# Title

Write the note. Link other notes with [[Note Title]], [[Note Title|label]] or [[Note Title#Heading]].
One note per entity. If you mention something that deserves its own note, link it even if the note doesn't exist yet; it will show up as an unresolved link to fill in later.

Time-sensitive facts (prices, deadlines, who currently holds a role, a status): write the **source and an as-of date**, for example "Rent is $1,850 (lease, as of 2026-11-01)". A fact without a date is a claim that may be stale.
Facts that another system owns (course deadlines in the school portal, calendar events, balances) are linked or referenced here, not restated: see "One owner per kind of data" in `BRAIN-CONVENTIONS.md`.
