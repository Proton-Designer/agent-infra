# ADR 0005: Docker Compose on OrbStack, with host-native pieces where needed

Status: Accepted (2026-11-20), revisit if RAM is tight

## Decision
Neo4j, hub, brain-indexer, brain-mcp in one compose file under OrbStack. Native via launchd: Tailscale, cloudflared, Ollama (Metal GPU), hub-node (needs host `claude` and tmux).

## Alternatives considered
- **Docker Desktop**: VM may reserve up to half of RAM; doesn't return memory as readily [HUB-85]. Rejected.
- **Colima**: open source, free for any use; slightly more manual. Use it if OrbStack's commercial licence applies [KG-18].
- **All native (uv + launchd + `brew install neo4j`)**: saves the VM overhead (~0.3-1 GB), loses one-command reproducibility [KG-5]. Valid fallback.

## Consequences
One `make up`; all images ARM64; same compose works on an Oracle Always Free Arm VM if ever moved.
