"""Embeddings for hybrid search (docs/10 §7, ADR 0001: pointers only).

What is embedded: the note's TITLE, ALIASES, TAGS and its EXPLICIT frontmatter summary, nothing else (with BRAIN_ABSTRACT=1
also its frontmatter `abstract` and `topics`, which the indexer then keeps on the node).
Never the body: an auto-generated summary is the start of the body, so it is excluded too
(`summary_source == "auto"` contributes nothing). The text is built here from graph properties, so
the same function serves the indexer (new/changed notes) and the catch-up pass.

The vector lives on the :Note node (`embedding`) with `embed_src` = hash of the embedded text and
`embed_done` = the hash the vector was computed for: a note is re-embedded only when its text hash
changes. The embedding model and its dimensions are detected once and stored in a :BrainMeta node;
changing the model drops and recreates the vector index. Ollama being down is logged and skipped:
indexing never waits for it. Feature flag BRAIN_EMBEDDINGS=off|ollama (off = no embedding code runs).
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import math
from collections.abc import Sequence
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

log = logging.getLogger("brain.embed")

DEFAULT_MODEL = "nomic-embed-text"
DEFAULT_URL = "http://127.0.0.1:11434"
MAX_TEXT_CHARS = 1500
BATCH = 32
TIMEOUT_S = 30.0
QUERY_TIMEOUT_S = 5.0
PROBE_TEXT = "dimension probe"  # a constant: never note text


class EmbedError(Exception):
    """The embedder could not produce vectors (Ollama down, bad answer). Safe to log."""


class ModelMismatch(EmbedError):
    """brain-mcp's BRAIN_EMBED_MODEL is not the model the stored vectors were made with (or none are
    recorded): query vectors would not be comparable. Safe to show to a caller."""


class Embedder(Protocol):
    model: str

    async def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


def loopback_url(url: str) -> str:
    """Embedding text goes only to a local Ollama: the URL must be http(s) on a loopback host."""
    u = urlsplit(url)
    host = (u.hostname or "").lower()
    ok = host == "localhost"
    try:
        ok = ok or ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    if u.scheme not in ("http", "https") or not ok or u.username or u.password:
        raise ValueError("BRAIN_OLLAMA_URL must be an http(s) URL on a loopback host")
    return url.rstrip("/")


def embed_text(
    title: str,
    aliases: Sequence[str],
    tags: Sequence[str],
    summary: str,
    summary_source: str,
    abstract: str = "",
    topics: Sequence[str] = (),
) -> str:
    """The ONLY text that is ever embedded."""
    parts = [title.strip()]
    if aliases:
        parts.append("aliases: " + ", ".join(a.strip() for a in aliases if a.strip()))
    if tags:
        parts.append("tags: " + ", ".join(tags))
    if summary_source == "explicit" and summary.strip():
        parts.append(summary.strip())
    if topics:
        parts.append("topics: " + ", ".join(topics))
    if abstract.strip():
        parts.append(abstract.strip())
    return "\n".join(p for p in parts if p)[:MAX_TEXT_CHARS]


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class OllamaEmbedder:
    """Ollama `POST /api/embed` {model, input: [..]} -> {"embeddings": [[..], ..]}."""

    def __init__(
        self,
        url: str = DEFAULT_URL,
        model: str = DEFAULT_MODEL,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = TIMEOUT_S,
    ) -> None:
        self.url, self.model, self._client, self.timeout_s = (
            loopback_url(url),
            model,
            client,
            timeout_s,
        )

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        client = self._client or httpx.AsyncClient(timeout=self.timeout_s)
        try:
            r = await client.post(
                f"{self.url}/api/embed", json={"model": self.model, "input": list(texts)},
                timeout=self.timeout_s,
            )  # fmt: skip
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise EmbedError(f"ollama unavailable: {type(e).__name__}") from None
        finally:
            if self._client is None:
                await client.aclose()
        vecs = data.get("embeddings") if isinstance(data, dict) else None
        if (
            not isinstance(vecs, list)
            or len(vecs) != len(texts)
            or not all(
                isinstance(v, list) and v and all(isinstance(x, int | float) for x in v)
                for v in vecs
            )
            or len({len(v) for v in vecs}) != 1
        ):
            raise EmbedError("ollama returned an unexpected embeddings payload")
        return [[float(x) for x in v] for v in vecs]


class FakeEmbedder:
    """Deterministic bag-of-words hashing embedder for tests: texts sharing words are close. Records
    every input so a test can assert exactly what would have been sent."""

    def __init__(self, dims: int = 32, model: str = "fake-embed") -> None:
        self.dims, self.model = dims, model
        self.inputs: list[str] = []
        self.calls = 0
        self.down = False

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls += 1
        if self.down:
            raise EmbedError("fake embedder is down")
        out = []
        for t in texts:
            self.inputs.append(t)
            v = [0.0] * self.dims
            for w in t.casefold().replace(",", " ").replace(":", " ").split():
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % self.dims] += 1.0
            norm = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / norm for x in v])
        return out


class EmbedStore(Protocol):
    """What the embedding stage needs from the graph (brain/graph.py implements it)."""

    async def embedding_meta(self) -> dict[str, Any] | None: ...
    async def ensure_vector_index(self, model: str, dims: int) -> None: ...
    async def pending_embeddings(self, limit: int) -> list[dict[str, Any]]: ...
    async def set_embedding(self, drive_id: str, embed_src: str, vector: list[float]) -> bool: ...


class EmbedStage:
    """Embeds notes whose text hash changed. `run()` never raises: failures are logged and retried
    on the next batch."""

    def __init__(self, store: EmbedStore, embedder: Embedder, batch: int = BATCH) -> None:
        self.store, self.embedder, self.batch = store, embedder, batch
        self.dims: int | None = None
        self._down_logged = False

    def reset(self) -> None:
        """The graph was cleared (rebuild): the stored model/dims are gone, detect them again."""
        self.dims = None

    async def _ready(self) -> bool:
        """Detect the dimensions once (stored in the graph) and make sure the vector index fits."""
        if self.dims is not None:
            return True
        meta = await self.store.embedding_meta()
        if meta and meta.get("model") == self.embedder.model and meta.get("dims"):
            dims = int(meta["dims"])
        else:  # first run or the model changed: probe with a constant, never with note text
            (probe,) = await self.embedder.embed([PROBE_TEXT])
            dims = len(probe)
        await self.store.ensure_vector_index(self.embedder.model, dims)
        self.dims = dims
        return True

    async def run(self, max_notes: int = 2000) -> int:
        done = 0
        try:
            await self._ready()
            while done < max_notes:
                rows = await self.store.pending_embeddings(self.batch)
                if not rows:
                    break
                texts = [
                    embed_text(r["title"], r["aliases"] or [], r["tags"] or [], r["summary"] or "", r["summary_source"] or "",
                               r.get("abstract") or "", r.get("topics") or [])
                    for r in rows
                ]  # fmt: skip
                vecs = await self.embedder.embed(texts)
                for r, v in zip(rows, vecs, strict=True):
                    if self.dims is not None and len(v) != self.dims:
                        raise EmbedError("embedding size changed: model switched without a reset")
                    if await self.store.set_embedding(r["drive_id"], r["embed_src"], v):
                        done += 1
            self._down_logged = False
        except EmbedError as e:
            if not self._down_logged:  # once per outage, no note text, no drive ids
                log.warning("embedding skipped: %s", e)
                self._down_logged = True
        except Exception as e:  # a graph hiccup must never fail an indexer batch
            log.warning("embedding stage failed: %s", type(e).__name__)
        return done
