"""THE KEEPER's table: every service it looks at, one entry each, roots first (ops/keeper.py decides from it). Standard library
only, and no syntax newer than Python 3.9: the keeper must still run when this project's own Python does not."""

from __future__ import annotations

from dataclasses import dataclass

MINUTE = 60


@dataclass(frozen=True)
class Service:
    name: str
    label: str  # the launchd job
    called: str  # in a sentence for Ayman
    needs: tuple = ()  # while one of these is not well, this one is left alone: a restart would not help
    silent_after: int = 5  # looks without an answer, one a minute
    loop_after: int = 5  # looks that say "one of my loops has ended"
    kill_after: int = 45  # seconds after TERM until KILL, when the same process is still there
    start: int = 2 * MINUTE  # seconds a new start may take until it answers
    loads: bool = True  # may be loaded when it is installed, not loaded and nobody noted why


TABLE = (
    # writes its store when it is asked to stop: cutting that short costs a recovery at the next start
    Service(
        "neo4j",
        "com.agent-infra.neo4j",
        "The Brain's database",
        kill_after=90,
        start=3 * MINUTE,
    ),
    Service("hub", "com.agent-infra.hub", "The hub", silent_after=3),
    Service("brain-mcp", "com.agent-infra.brain-mcp", "The Brain", needs=("neo4j", "hub")),
    Service(
        "brain-indexer", "com.agent-infra.brain-indexer", "The Brain's indexer", needs=("neo4j",)
    ),
    # another program's job (Homebrew's): asked to stop, never loaded or unloaded
    Service("ollama", "sh.brew.ollama", "The local AI model", silent_after=10, loads=False),
)
