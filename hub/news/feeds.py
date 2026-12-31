"""The free public sources and how each is read. Everything in them is outside words; nothing of Ayman's is ever sent.

kind: lab = the maker's own post, press = a newspaper, talk = what many people discuss, quiet = what is out but little noticed."""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit, urlunsplit

from hub.items.plan import clean

MAX_BYTES = 4_000_000
AI = re.compile(
    r"\b(AI|A\.I\.|LLMs?|GPT\S*|Claude|Anthropic|OpenAI|Gemini|DeepMind|Llama|Mistral|Qwen|DeepSeek|Kimi|Grok|xAI|Nvidia|"
    r"machine learning|neural|transformers?|diffusion|agents?|agentic|MCP|inference|embeddings?|chatbots?|Codex|Copilot)\b",
    re.I,
)


@dataclass(frozen=True)
class Item:
    source: str
    kind: str
    title: str
    link: str
    at: datetime | None  # None: the source gives no date
    points: int = 0

    @property
    def id(self) -> str:
        p = urlsplit(self.link)
        bare = urlunsplit(("", p.netloc.removeprefix("www."), p.path.rstrip("/"), "" if "utm_" in p.query else p.query, ""))  # fmt: skip
        return hashlib.sha256(bare.encode()).hexdigest()[:24]


@dataclass(frozen=True)
class Source:
    name: str
    kind: str
    url: str
    read: Callable[[Source, bytes], list[Item]]


def _item(s: Source, title: str, link: str, at: datetime | None, points: int = 0) -> Item | None:
    link = urljoin(s.url, link.strip())
    title = clean(re.sub(r"<[^>]+>", " ", title), 200)
    if not title or urlsplit(link).scheme not in ("http", "https") or len(link) > 500:
        return None
    return Item(s.name, s.kind, title, link, at, points)


def when(text: str | None) -> datetime | None:
    if not text:
        return None
    text = text.strip()
    try:
        got = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            got = parsedate_to_datetime(text)
        except (ValueError, TypeError):
            return None
    return (got if got.tzinfo else got.replace(tzinfo=UTC)).astimezone(UTC)


def _number(value: object) -> int:
    return value if isinstance(value, int) and 0 <= value < 10**9 else 0


# ---- the shapes ------------------------------------------------------------------------------------
def feed(s: Source, body: bytes) -> list[Item]:
    """RSS or Atom."""
    if b"<!ENTITY" in body:  # a feed needs none, and they can be made to blow up
        return []
    out = []
    for x in ET.fromstring(body).iter():  # noqa: S314
        if x.tag.rpartition("}")[2] not in ("item", "entry"):
            continue
        f: dict[str, str] = {}
        for c in x:
            name = c.tag.rpartition("}")[2]
            if name == "link" and c.get("href"):
                if c.get("rel", "alternate") == "alternate":
                    f["link"] = c.get("href") or ""
            elif c.text and name not in f:
                f[name] = c.text
        at = when(f.get("pubDate") or f.get("published") or f.get("updated") or f.get("date"))
        if got := _item(s, f.get("title", ""), f.get("link", ""), at):
            out.append(got)
    return out


def _rows(body: bytes, key: str | None = None) -> list[dict]:
    got = json.loads(body)
    got = got.get(key) if key and isinstance(got, dict) else got
    return [r for r in got if isinstance(r, dict)] if isinstance(got, list) else []


def hacker_news(s: Source, body: bytes) -> list[Item]:
    out = []
    for r in _rows(body, "hits"):
        title, points = str(r.get("title") or ""), _number(r.get("points"))
        if points < 80 or not AI.search(title):
            continue
        link = str(r.get("url") or f"https://news.ycombinator.com/item?id={r.get('objectID')}")
        if got := _item(s, title, link, when(r.get("created_at")), points):
            out.append(got)
    return out


def papers(s: Source, body: bytes) -> list[Item]:
    out = []
    for r in _rows(body):
        p = r.get("paper") or {}
        if got := _item(s, str(p.get("title") or ""), f"/papers/{p.get('id')}", when(r.get("publishedAt")), _number(p.get("upvotes"))):  # fmt: skip
            out.append(got)
    return out


def models(s: Source, body: bytes) -> list[Item]:
    out = []
    for r in _rows(body):
        name = str(r.get("id") or "")
        if got := _item(s, f"New model: {name}", f"/{name}", when(r.get("createdAt")), _number(r.get("likes"))):  # fmt: skip
            out.append(got)
    return out


def register(s: Source, body: bytes) -> list[Item]:
    out = []
    for r in _rows(body, "results"):
        if got := _item(s, str(r.get("title") or ""), str(r.get("html_url") or ""), when(r.get("publication_date"))):  # fmt: skip
            out.append(got)
    return out


def anthropic(s: Source, body: bytes) -> list[Item]:
    """There is no feed: the posts linked on the page, their title from the address. No dates."""
    slugs = dict.fromkeys(re.findall(r'href="/news/([a-z0-9][a-z0-9-]{3,120})"', body.decode("utf-8", "replace")))  # fmt: skip
    return [i for x in slugs if (i := _item(s, x.replace("-", " ").capitalize(), f"/news/{x}", None))]  # fmt: skip


def releases(s: Source, body: bytes) -> list[Item]:
    return [
        Item(i.source, i.kind, clean(f"{s.name} {i.title}", 200), i.link, i.at)
        for i in feed(s, body)
    ]


_HF = "https://huggingface.co/api/models?sort=createdAt&direction=-1&limit=10&author="
SOURCES: tuple[Source, ...] = (
    Source("OpenAI", "lab", "https://openai.com/news/rss.xml", feed),
    Source("Anthropic", "lab", "https://www.anthropic.com/news", anthropic),
    Source("Google DeepMind", "lab", "https://deepmind.google/blog/rss.xml", feed),
    Source("Google Research", "lab", "https://research.google/blog/rss/", feed),
    Source("Google", "lab", "https://blog.google/technology/ai/rss/", feed),
    Source("Hugging Face", "lab", "https://huggingface.co/blog/feed.xml", feed),
    Source("Mistral", "lab", "https://mistral.ai/news/rss", feed),
    Source("Qwen", "lab", "https://qwenlm.github.io/blog/index.xml", feed),
    Source("NVIDIA", "lab", "https://blogs.nvidia.com/feed/", feed),
    Source("Microsoft Research", "lab", "https://www.microsoft.com/en-us/research/feed/", feed),
    Source("TechCrunch", "press", "https://techcrunch.com/category/artificial-intelligence/feed/", feed),
    Source("The Verge", "press", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml", feed),
    Source("Ars Technica", "press", "https://arstechnica.com/ai/feed/", feed),
    Source("Wired", "press", "https://www.wired.com/feed/tag/ai/latest/rss", feed),
    Source("MIT Technology Review", "press", "https://www.technologyreview.com/topic/artificial-intelligence/feed", feed),
    Source("The Decoder", "press", "https://the-decoder.com/feed/", feed),
    Source("Hacker News", "talk", "https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=60", hacker_news),
    Source("Simon Willison", "quiet", "https://simonwillison.net/atom/everything/", feed),
    Source("Import AI", "quiet", "https://importai.substack.com/feed", feed),
    Source("Hugging Face papers", "quiet", "https://huggingface.co/api/daily_papers?limit=40", papers),
    Source("Claude Code", "quiet", "https://github.com/anthropics/claude-code/releases.atom", releases),
    Source("MCP", "quiet", "https://github.com/modelcontextprotocol/modelcontextprotocol/releases.atom", releases),
    Source("US Federal Register", "quiet", "https://www.federalregister.gov/api/v1/documents.json?conditions[term]=%22artificial+intelligence%22&order=newest&per_page=20", register),
    *(Source(f"Hugging Face: {who}", "quiet", _HF + who, models)
      for who in ("openai", "google", "meta-llama", "mistralai", "Qwen", "deepseek-ai", "moonshotai", "nvidia", "microsoft")),
)  # fmt: skip

FRESH = timedelta(days=4)
