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
    # (part, seconds it may be silent) of the sign of life it leaves (ops/beats.py); () = it leaves none
    parts: tuple = ()
    # not started by `ops run`, so nothing records its starts: the keeper counts the new processes it sees
    counted: bool = False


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
    # its address says "alive" also when the loop that reads Drive hangs: the sign of life says that
    Service(
        "brain-indexer",
        "com.agent-infra.brain-indexer",
        "The Brain's indexer",
        needs=("neo4j",),
        parts=(("poll", 20 * MINUTE),),
    ),
    # another program's job (Homebrew's): asked to stop, never loaded or unloaded
    Service("ollama", "sh.brew.ollama", "The local AI model", silent_after=10, loads=False),
    # no address to ask, only the sign of life; the silence a part may have is in its own limit, and three looks on top of it, so
    # that what is well again within two is left alone, as everywhere
    Service(
        "team-supervisor",
        "com.agent-infra.team-supervisor",
        "The team supervisor",
        silent_after=3,
        counted=True,
        parts=(
            ("main", 15 * MINUTE),  # a team being set up may take that long
            ("members", 3 * MINUTE),
            ("machine", 3 * MINUTE),
            ("disk", 20 * MINUTE),  # a pass every 5 minutes, and its `du` may take 5
            ("memory", 15 * MINUTE),
            ("guard", 15 * MINUTE),
            ("jobs", 5 * MINUTE),
        ),
    ),
    Service(
        "hub-node",
        "com.agent-infra.hub-node",
        "The program that wakes agents",
        needs=("hub",),
        silent_after=3,
        parts=(("link", 5 * MINUTE),),
        counted=True,
    ),
    # never loaded by the keeper: its installer leaves the job unloaded on purpose while its Keychain item is missing
    Service(
        "librarian",
        "com.agent-infra.librarian",
        "The librarian's watcher",
        silent_after=3,
        loads=False,
        parts=(("ensure", 12 * MINUTE),),
    ),
    Service(
        "resources",
        "com.agent-infra.resources",
        "The resource manager",
        silent_after=3,
        parts=(("watch", 5 * MINUTE),),
    ),
)
