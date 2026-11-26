"""`uv run python -m brain.eval run --config v1 --questions data/brain-eval/questions.draft.yaml --out <report.json>`

Searches the LIVE graph in read transactions, with the same BRAIN_* settings as brain-mcp. Writes <out> and <out>.txt."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from brain.eval import questions, runner
from brain.mcp.reader import BrainReader


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m brain.eval", description="Brain search eval")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="score one search config, optionally against a second")
    r.add_argument("--config", choices=sorted(runner.CONFIGS), default="v1")
    r.add_argument("--compare", choices=sorted(runner.CONFIGS))
    r.add_argument("--questions", type=Path, required=True)
    r.add_argument("--domain", action="append", default=[], help="see only these domains (default: all)")  # fmt: skip
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--repeat", type=int, default=1, help="timed searches per question")
    return p


async def run(args: argparse.Namespace, reader: BrainReader) -> str:
    report = await runner.evaluate(
        reader,
        runner.caller(args.domain),
        questions.load(args.questions),
        args.config,
        args.compare,
        args.repeat,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    text = runner.table(report)
    args.out.with_suffix(".txt").write_text(text)
    return text


async def _live(args: argparse.Namespace) -> str:
    from neo4j import AsyncGraphDatabase

    from brain.mcp.config import BrainMcpSettings
    from brain.mcp.reader import Neo4jReader

    s = BrainMcpSettings()
    embedder = None
    if s.embeddings == "ollama":
        from brain.embed import OllamaEmbedder

        embedder = OllamaEmbedder(s.ollama_url, s.embed_model)
    async with AsyncGraphDatabase.driver(
        s.neo4j_uri, auth=(s.neo4j_user, s.neo4j_secret()), notifications_min_severity="OFF"
    ) as driver:
        return await run(args, Neo4jReader(driver, s.neo4j_database, embedder))


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        print(asyncio.run(_live(args)), end="")
    except (OSError, ValueError) as e:
        print(f"brain.eval: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
