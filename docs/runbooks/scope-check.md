# Scope check: did a change do what its card asked, and only that?

Runs by itself (`hub/teams/scope.py`, with `HUB_PIPELINE_TRUTH=1`): once a minute the hub looks at cards in review whose branch tip it
has not seen yet. Only the lead of the card's team sees the result, as `scope` on the card and in `list_pipeline`. Nothing is refused,
nobody is rung, no message is sent.

- **By rule, always on, no model:** files outside the card's `may_touch` (one line for all of them), test files deleted, tests newly skipped.
  Short names count (`hub/teams/blockers.py, blocked_clock.py`). Files that came in with another card's commits are left out.
- **By another model than the writer's, off by default:** `HUB_SCOPE_READER=on`. Opus reads Sonnet's work and Sonnet reads Opus's, on the
  first account of `HUB_SORTER_ACCOUNTS`. One session per new commit in review, one at a time. It gets the card, its spec file, the commit
  messages and up to 160,000 characters of the diff. What it says counts only if it points at a real line of the diff; "left out" has no line.
- **A spec file** (`Spec: /path/x.md` on the card) is read only from the card's repository and from the folders in `HUB_SCOPE_SPEC_FOLDERS` (empty by
  default), links followed, `.md` up to 100 KB. Otherwise the card says "spec not read" and only its own words are used.
- **"scope not checked":** a repository the hub does not read, a commit that is gone, a branch that is already on main. Only the card says so.

It sees changes in git only. Files deleted on disk that git does not hold are not in any diff.

By hand, for any commit: `PYTHONPATH=. uv run python scripts/scope_check.py --card ID --sha SHA [--rules-only]`.
