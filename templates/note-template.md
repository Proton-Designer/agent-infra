---
type: concept            # person | company | project | area | decision | meeting | concept | source | task
title:                   # optional; defaults to the file name
aliases: []
tags: []
summary:                 # one line, <= 300 characters. This is what agents see in search results.
status:
owner:                   # "[[Person]]"
relations:               # whitelisted keys: part_of, works_with, works_at, owns, depends_on, decided_in, about, related_to
  part_of:
  related_to: []
created: YYYY-MM-DD
---

# Title

Write the note. Link other notes with [[Note Title]], [[Note Title|label]] or [[Note Title#Heading]].
One note per entity. If you mention something that deserves its own note, link it even if the note doesn't exist yet; it will show up as an unresolved link to fill in later.
