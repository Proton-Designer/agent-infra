"""The free public sources and how each is read. Everything in them is outside words; nothing of Ayman's is ever sent.

kind: lab = the maker's own post, press = a newspaper, talk = what many people discuss, quiet = what is out but little noticed.
first: the source speaks of its own work or keeps the official record, so what it says counts as confirmed. Each of the three feeds
(FEEDS) has its own sources: `in_feed`."""

from __future__ import annotations

import hashlib
import html
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit, urlunsplit

from hub.items.plan import clean

MAX_BYTES, ABOUT_MAX = 4_000_000, 300
# advancements, hype, quiet signal: chosen in this order, each told what the ones before it took
FEEDS = ("new", "talk", "quiet")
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
    about: str = ""  # the source's own summary, its first words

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
    first: bool = False
    few: int = 0  # below this many points a day after it came out, hardly anybody noticed it; 0 = it counts none

    @property
    def official(self) -> bool:
        return self.first or self.kind == "lab"


def in_feed(s: Source) -> tuple[str, ...]:
    """Close readers stand in both of the calm feeds: they are often the first to write of a new price or version. An uploaded model
    says only its name, which is no advancement yet: it can be a quiet signal at most."""
    if s.kind in ("press", "talk"):
        return ("talk",)
    return ("new",) if s.kind == "lab" else ("quiet",) if s.read is models else ("new", "quiet")


def _item(
    s: Source, title: str, link: str, at: datetime | None, points: int = 0, about: str = ""
) -> Item | None:
    link = urljoin(s.url, link.strip())
    title = clean(re.sub(r"<[^>]+>", " ", title), 200)
    # an address has no space, line break or hidden character in it. urljoin hands back an http link from an https feed exactly
    # as the feed wrote it, so a second line would travel with it
    if any(ch.isspace() or not ch.isprintable() for ch in link):
        return None
    if not title or urlsplit(link).scheme not in ("http", "https") or len(link) > 500:
        return None
    about = clean(re.sub(r"<[^>]*>?", " ", html.unescape(about[:4000])), ABOUT_MAX)
    return Item(s.name, s.kind, title, link, at, points, about)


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
        about = f.get("description") or f.get("summary") or ""
        if got := _item(s, f.get("title", ""), f.get("link", ""), at, about=about):
            out.append(got)
    return out


def ai_only(s: Source, body: bytes) -> list[Item]:
    """A feed about more than AI."""
    return [i for i in feed(s, body) if AI.search(f"{i.title} {i.about}")]


def incidents(s: Source, body: bytes) -> list[Item]:
    """The database lists every report of an incident: one of each is enough."""
    out: dict[str, Item] = {}
    for i in feed(s, body):
        found = re.search(r"/cite/(\d+)", i.about)
        out.setdefault(found[1] if found else i.id, i)
    return list(out.values())


def _rows(body: bytes, key: str | None = None) -> list[dict]:
    got = json.loads(body)
    got = got.get(key) if key and isinstance(got, dict) else got
    return [r for r in got if isinstance(r, dict)] if isinstance(got, list) else []


def hacker_news(s: Source, body: bytes) -> list[Item]:
    """The busy one: what many discuss. The quiet one keeps counting what it has seen: a day later its points say if it was noticed."""
    out = []
    for r in _rows(body, "hits"):
        title, points = str(r.get("title") or ""), _number(r.get("points"))
        if points < (80 if s.kind == "talk" else 10) or not AI.search(title):
            continue
        link = str(r.get("url") or f"https://news.ycombinator.com/item?id={r.get('objectID')}")
        if got := _item(s, title, link, when(r.get("created_at")), points):
            out.append(got)
    return out


def papers(s: Source, body: bytes) -> list[Item]:
    out = []
    for r in _rows(body):
        p = r.get("paper") or {}
        if got := _item(s, str(p.get("title") or ""), f"/papers/{p.get('id')}", when(r.get("submittedOnDailyAt") or r.get("publishedAt")), _number(p.get("upvotes")), str(p.get("summary") or "")):  # fmt: skip
            out.append(got)
    return out


def models(s: Source, body: bytes) -> list[Item]:
    out = []
    for r in _rows(body):
        name = str(r.get("id") or "")
        does = str(r.get("pipeline_tag") or "").replace("-", " ")
        if got := _item(
            s,
            f"New model: {name}",
            f"/{name}",
            when(r.get("createdAt")),
            _number(r.get("likes")),
            does,
        ):
            out.append(got)
    return out


def register(s: Source, body: bytes) -> list[Item]:
    """Its search looks into the whole text: a notice that has AI only somewhere inside is left out."""
    out = []
    for r in _rows(body, "results"):
        if got := _item(s, str(r.get("title") or ""), str(r.get("html_url") or ""), when(r.get("publication_date")), about=str(r.get("abstract") or "")):  # fmt: skip
            out.append(got)
    return [i for i in out if AI.search(f"{i.title} {i.about}")]


def linked(s: Source, body: bytes) -> list[Item]:
    """A maker without a feed: the posts its page links to, their title from the address. No dates."""
    base = re.escape(urlsplit(s.url).path.rstrip("/"))
    slugs = dict.fromkeys(re.findall(rf'href="{base}/([a-z0-9][a-z0-9-]{{3,120}})/?"', body.decode("utf-8", "replace")))  # fmt: skip
    return [i for x in slugs if (i := _item(s, x.replace("-", " ").capitalize(), f"{s.url}/{x}", None))]  # fmt: skip


def releases(s: Source, body: bytes) -> list[Item]:
    return [
        Item(i.source, i.kind, clean(f"{s.name} {i.title}", 200), i.link, i.at, about=i.about)
        for i in feed(s, body)
    ]


_HF = "https://huggingface.co/api/models?sort=createdAt&direction=-1&limit=10&author="
HN_FEW = "Hacker News (quiet)"
_HN = "https://hn.algolia.com/api/v1/"
SOURCES: tuple[Source, ...] = (
    # advancements: who made it says it
    Source("OpenAI", "lab", "https://openai.com/news/rss.xml", feed),
    Source("Anthropic", "lab", "https://www.anthropic.com/news", linked),
    Source("xAI", "lab", "https://x.ai/news", linked),
    Source("Cohere", "lab", "https://cohere.com/blog", linked),
    Source("Google DeepMind", "lab", "https://deepmind.google/blog/rss.xml", feed),
    Source("Google Research", "lab", "https://research.google/blog/rss/", feed),
    Source("Google", "lab", "https://blog.google/technology/ai/rss/", feed),
    Source("Hugging Face", "lab", "https://huggingface.co/blog/feed.xml", feed),
    Source("Mistral", "lab", "https://mistral.ai/news/rss", feed),
    Source("Qwen", "lab", "https://qwenlm.github.io/blog/index.xml", feed),
    Source("NVIDIA", "lab", "https://blogs.nvidia.com/feed/", feed),
    Source("Microsoft Research", "lab", "https://www.microsoft.com/en-us/research/feed/", feed),
    Source("Apple ML Research", "lab", "https://machinelearning.apple.com/rss.xml", feed),
    # hype: newspapers, what many discuss, what went wrong
    Source("TechCrunch", "press", "https://techcrunch.com/category/artificial-intelligence/feed/", feed),
    Source("The Verge", "press", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml", feed),
    Source("Ars Technica", "press", "https://arstechnica.com/ai/feed/", feed),
    Source("Wired", "press", "https://www.wired.com/feed/tag/ai/latest/rss", feed),
    Source("MIT Technology Review", "press", "https://www.technologyreview.com/topic/artificial-intelligence/feed", feed),
    Source("The Decoder", "press", "https://the-decoder.com/feed/", feed),
    Source("The Guardian", "press", "https://www.theguardian.com/technology/artificialintelligenceai/rss", feed),
    Source("Futurism", "press", "https://futurism.com/categories/ai-artificial-intelligence/feed", feed),
    Source("404 Media", "press", "https://www.404media.co/rss/", ai_only),
    Source("AI Incident Database", "press", "https://incidentdatabase.ai/rss.xml", incidents),
    Source("Hacker News", "talk", _HN + "search?tags=front_page&hitsPerPage=60", hacker_news),
    # X (Twitter) belongs here once Ayman has a paid API account: its token goes with `fetch`, its posts through a reader like hacker_news
    # advancements or quiet signal: first hand, mostly unnoticed
    Source("Hugging Face papers", "quiet", "https://huggingface.co/api/daily_papers?limit=40", papers, True, 30),
    Source("Claude Code", "quiet", "https://github.com/anthropics/claude-code/releases.atom", releases, True),
    Source("MCP", "quiet", "https://github.com/modelcontextprotocol/modelcontextprotocol/releases.atom", releases, True),
    Source("US Federal Register", "quiet", "https://www.federalregister.gov/api/v1/documents.json?conditions[term]=%22artificial+intelligence%22&order=newest&per_page=20", register, True),
    Source("NIST", "quiet", "https://www.nist.gov/news-events/news/rss.xml", ai_only, True),
    Source("UK AI Security Institute", "quiet", "https://www.gov.uk/search/news-and-communications.atom?organisations%5B%5D=ai-security-institute", feed, True),
    Source("European Commission", "quiet", "https://digital-strategy.ec.europa.eu/en/rss.xml", ai_only, True),
    *(Source(f"Hugging Face: {who}", "quiet", _HF + who, models, True, 50)
      for who in ("openai", "google", "meta-llama", "mistralai", "Qwen", "deepseek-ai", "moonshotai", "nvidia", "microsoft")),
    # quiet signal: people who read closely
    Source("Simon Willison", "quiet", "https://simonwillison.net/atom/everything/", feed),
    Source("Import AI", "quiet", "https://importai.substack.com/feed", feed),
    Source("Interconnects", "quiet", "https://www.interconnects.ai/feed", feed),
    Source("Epoch AI", "quiet", "https://epochai.substack.com/feed", feed),
    Source("CSET", "quiet", "https://cset.georgetown.edu/feed/", ai_only),
    Source("Alignment Forum", "quiet", "https://www.alignmentforum.org/feed.xml", feed),
    Source("Lobsters", "quiet", "https://lobste.rs/t/ai.rss", feed),
    Source(HN_FEW, "quiet", _HN + "search_by_date?tags=story&query=AI&hitsPerPage=400&numericFilters=points%3E10", hacker_news, few=80),
)  # fmt: skip

FRESH = timedelta(days=7)
SETTLED = timedelta(hours=24)  # before that, few points only mean that it is new
