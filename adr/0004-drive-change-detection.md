# ADR 0004: Detect Drive changes by polling the Changes API

Status: Accepted (2026-11-20)

## Decision
Poll `changes.list` every ~45 s with a persisted page token; filter to the brain folder by walking `parents` with a cached folder set; skip unchanged files by `md5Checksum` [KG-43][KG-44][KG-47].

## Alternatives considered
- **Push (`changes.watch`)**: sub-second, but needs a public HTTPS webhook and re-registration at least weekly; payload is empty so you still call `changes.list` [KG-46]. Deferred; may be added as a "poll now" doorbell.
- **Read the local Drive for desktop folder with FSEvents**: no OAuth, instant, but loses stable Drive file IDs (the whole point of pointers), depends on the sync app's health, streamed files need hydration [KG §4]. Rejected for the Mini; fine for Obsidian on the MacBook.
- **Service account instead of OAuth**: no refresh tokens, but sees only items shared with it [KG-56]. Acceptable alternative.

## Consequences
Up to a minute of lag; negligible quota use; the OAuth app must be "In production" to avoid 7-day refresh-token expiry [KG-52].
