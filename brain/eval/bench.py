"""W2-4 speed benchmark on a THROWAWAY Neo4j (testcontainers) with an in-memory Drive: p50/p95 wall time per search config and per
read_note mode. `uv run python -m brain.eval.bench --out <dir> [--notes 500] [--repeat 5]`

It takes no URI or password on purpose: it wipes its database, so it only ever talks to the container it started. The Drive here
answers at once, so a read's time is what the Brain adds on top of the Drive fetch (the same fetch in every mode)."""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import time
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from brain import search
from brain.embed import DEFAULT_MODEL, DEFAULT_URL, EmbedStage, FakeEmbedder, OllamaEmbedder
from brain.eval import latency, runner
from brain.eval.questions import Question
from brain.graph import Neo4jGraph
from brain.mcp import tools
from brain.mcp.access import from_introspection
from brain.mcp.reader import Neo4jReader
from brain.mcp.source import NullReindexer
from brain.model import DriveFile, Link, ParsedNote
from brain.usage import estimate_tokens

IMAGE = "neo4j:2026.10"
WORDS = (
    "pricing roadmap client invoice server backup health travel family budget hiring contract research design launch "
    "security review meeting vendor license insurance recipe training garden vehicle charger battery supplier audit"
).split()
SIZES = {"small": 1_500, "large": 40_000}  # characters of note text
SECTION = "Section 3"


def note_text(rng: random.Random, size: int) -> str:
    out = ["---", "type: note", "summary: synthetic benchmark note", "---", ""]
    n = 0
    while sum(map(len, out)) < size:
        n += 1
        out += [f"## Section {n}", " ".join(rng.choice(WORDS) for _ in range(60)), ""]
    return "\n".join(out)


class MemoryDrive:
    def __init__(self, texts: dict[str, str]) -> None:
        self.texts = texts

    async def get_file(self, file_id: str) -> DriveFile:
        return DriveFile(drive_id=file_id, name=file_id + ".md", mime_type="text/markdown", md5="m",
                         modified_time="2026-11-01T00:00:00Z", parents=["fold"], size=len(self.texts[file_id]))  # fmt: skip

    async def download(self, file_id: str) -> bytes:
        return self.texts[file_id].encode()

    async def export(self, file_id: str, mime_type: str, max_bytes: int) -> bytes:
        raise NotImplementedError


async def seed(graph: Neo4jGraph, count: int, rng: random.Random) -> list[Question]:
    questions: list[Question] = []
    for i in range(count):
        a, b = rng.sample(WORDS, 2)
        title = f"{a} {b} {i}"
        area = ("Business/Acme", "Business/Other", "Personal/Health")[i % 3]
        await graph.upsert_note(
            DriveFile(drive_id=f"n{i:05d}", name=f"{title}.md", mime_type="text/markdown", path=f"{area}/{title}.md",
                      folder_id="fold", modified_time="2026-11-01T00:00:00Z", md5=str(i), size=100),
            ParsedNote(title=title, slug=title.replace(" ", "-"), domain=area.lower(), tags=[a],
                       summary=f"{a} and {b} " + " ".join(rng.choice(WORDS) for _ in range(12)),
                       summary_source="explicit", links=[Link(f"{b} {a} {rng.randrange(count)}", 1)]),
        )  # fmt: skip
        if i % max(1, count // 40) == 0:
            questions.append(Question(f"q{i}", "entity", f"{a} {b}", {f"n{i:05d}": 1.0}, "draft"))
    await graph.resolve_stubs()
    async with graph._driver.session() as s:  # noqa: SLF001
        await (await s.run("CALL db.index.fulltext.awaitEventuallyConsistentIndexRefresh()")).consume()  # fmt: skip
    return questions


async def read_modes(reader: Neo4jReader, repeat: int, rng: random.Random) -> dict[str, Any]:
    """read_note as brain-mcp runs it, for a note of each size: v1 (budgets off), preview, one section, the first full page."""
    out: dict[str, Any] = {}
    access = from_introspection(
        {"agent_id": "bench", "tier": "owner", "scopes": ["brain:read", "brain:read_content"]}
    )
    assert access is not None
    modes: dict[str, tuple[bool, dict[str, Any]]] = {
        "v1 full": (False, {}),
        "preview": (True, {}),
        "section": (True, {"section": SECTION}),
        "full page": (True, {"full": True}),
    }
    for label, size in SIZES.items():
        ids = [f"n{i:05d}" for i in range(0, 20)]
        source = MemoryDrive({i: note_text(rng, size) for i in ids})
        for mode, (budgets, args) in modes.items():
            state = SimpleNamespace(reader=reader, source=source, limiter=None, usage=None, budgets=budgets,
                                    reindexer=NullReindexer())  # fmt: skip
            request = SimpleNamespace(scope={"brain_access": access, "brain_state": state})
            ctx: Any = SimpleNamespace(request_context=SimpleNamespace(request=request))
            times: list[float] = []
            tokens: list[float] = []
            for n in range(repeat * len(ids) + 1):
                start = time.perf_counter()
                got = await tools.REGISTRY["read_note"].fn(ctx, drive_id=ids[n % len(ids)], **args)
                if n:  # the first call warms the plan
                    times.append((time.perf_counter() - start) * 1000)
                    tokens.append(estimate_tokens(got))
            out[f"{label} note ({size} chars), {mode}"] = latency.summary(times) | {
                "tokens": round(sum(tokens) / len(tokens))
            }
    return out


async def v2_runs(
    reader: Neo4jReader,
    questions: Sequence[Question],
    repeat: int,
    *,
    cold: bool = False,
    used: set[str] | None = None,
) -> dict[str, Any]:
    """brain/search.py as search_notes runs it, the questions in turn (not one question back to back). `cold`: the cached
    ranking is dropped before every search. `used`: the ids the usage prior is told were read."""
    access = runner.caller()
    times: list[float] = []
    tokens: list[float] = []
    await search.search(reader, access, questions[0].query, 8, None, [], "text", used)
    for _ in range(repeat):
        for q in questions:
            if cold:
                reader.__dict__.pop("_rankings", None)
            start = time.perf_counter()
            hits = await search.search(reader, access, q.query, 8, None, [], "text", used)
            times.append((time.perf_counter() - start) * 1000)
            tokens.append(estimate_tokens(hits))
    return latency.summary(times) | {"tokens": round(sum(tokens) / len(tokens))}


async def same_as_uncached(
    reader: Neo4jReader, questions: Sequence[Question], used: set[str]
) -> int:
    """How many searches differ (ids, order or score) from ranking a freshly read corpus. Must be 0."""
    access = runner.caller()
    different = 0
    for q in questions:
        for prior in (None, used):
            cached = await search.search(reader, access, q.query, 8, None, [], "text", prior)
            fresh = search.rank(await reader.corpus(access), q.query, 8, None, [], [], prior)
            different += cached != fresh
    return different


async def bench(url: str, password: str, args: argparse.Namespace) -> dict[str, Any]:
    rng = random.Random(24)
    graph = Neo4jGraph.connect(url, "neo4j", password, embeddings_enabled=True)
    try:
        await graph.ensure_schema()
        await graph.clear_all()
        questions = await seed(graph, args.notes, rng)
        embedder: Any = OllamaEmbedder(DEFAULT_URL, DEFAULT_MODEL)
        try:
            await embedder.embed(["probe"])
        except Exception:  # noqa: BLE001  no local Ollama: measure the graph side with stand-in vectors
            embedder = FakeEmbedder(dims=768)
        embedded = await EmbedStage(graph, embedder).run(max_notes=args.notes)
        if embedded != args.notes:  # a "+ vectors" number without vectors would be a lie
            raise RuntimeError(f"embedded {embedded} of {args.notes} notes")
        async with graph._driver.session() as s:  # noqa: SLF001
            await (await s.run("CALL db.awaitIndexes(300)")).consume()
        plain = Neo4jReader(graph._driver)  # noqa: SLF001
        vectors = Neo4jReader(graph._driver, None, embedder)  # noqa: SLF001
        access = runner.caller()
        configs: dict[str, Any] = {}
        for name, reader, config in (
            ("v1 (text)", plain, "v1"),
            ("v1 default + vectors", vectors, "hybrid"),
            ("hybrid v2, no vectors", plain, "v2-novec"),
            ("hybrid v2 + vectors", vectors, "v2"),
            ("hybrid v2 + vectors + PPR", vectors, "v2-ppr"),
        ):
            rows = await runner.run_config(reader, access, questions, config, args.repeat)
            configs[name] = latency.summary([t for r in rows for t in r["ms"]]) | {
                "tokens": round(sum(r["tokens"] for r in rows) / len(rows))
            }
        used = {f"n{i:05d}" for i in range(0, args.notes, 3)}
        configs["hybrid v2, cold ranking"] = await v2_runs(plain, questions, args.repeat, cold=True)
        configs["hybrid v2, warm, in turn"] = await v2_runs(plain, questions, args.repeat)
        configs["hybrid v2, warm, usage prior on"] = await v2_runs(
            plain, questions, args.repeat, used=used
        )
        return {
            "differs_from_uncached": await same_as_uncached(plain, questions, used),
            "notes": args.notes,
            "questions": len(questions),
            "embedder": embedder.model,
            "embedded": embedded,
            "pool": search.POOL,
            "search": configs,
            "read": await read_modes(plain, args.repeat, rng),
        }
    finally:
        await graph.close()


def table(report: dict[str, Any]) -> str:
    lines = [
        f"{report['notes']} synthetic notes, {report['questions']} questions, embedder {report['embedder']}"
        f" ({report['embedded']} embedded); in-memory Drive; cached v2 searches differing from uncached: {report['differs_from_uncached']}"
    ]
    for part in ("search", "read"):
        lines += ["", f"{part:<44} {'n':>5} {'p50 ms':>8} {'p95 ms':>8} {'tokens':>7}"]
        for name, s in report[part].items():
            lines.append(f"{name:<44} {s['samples']:>5} {s['p50_ms']:>8.1f} {s['p95_ms']:>8.1f} {s['tokens']:>7}")  # fmt: skip
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    from testcontainers.neo4j import Neo4jContainer  # a dev dependency

    p = argparse.ArgumentParser(prog="python -m brain.eval.bench", description=__doc__)
    p.add_argument("--out", type=Path, required=True, help="directory for bench-<notes>.json/.txt")
    p.add_argument("--notes", type=int, default=500)
    p.add_argument("--repeat", type=int, default=5)
    args = p.parse_args(argv)
    with Neo4jContainer(IMAGE) as c:
        report = asyncio.run(bench(c.get_connection_url(), c.password, args))
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / f"bench-{args.notes}.json").write_text(json.dumps(report, indent=2) + "\n")
    (args.out / f"bench-{args.notes}.txt").write_text(table(report))
    print(table(report), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
