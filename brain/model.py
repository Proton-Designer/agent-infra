"""Data model shared by the indexer (parser, Drive client) and the graph layer (docs/10 §3-4).

Plain dataclasses, no I/O. Pointers only: nothing here carries a note body (ADR 0001); a
ParsedNote holds the short summary and the link/relation structure, never the text.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Relationship types an agent may cause through `relations:` / `owner:` frontmatter. Cypher cannot
# parameterise relationship types, so graph code must take them from this tuple and nowhere else.
RELATION_WHITELIST: tuple[str, ...] = (
    "PART_OF",
    "WORKS_WITH",
    "WORKS_AT",
    "OWNS",
    "DEPENDS_ON",
    "DECIDED_IN",
    "ABOUT",
    "RELATED_TO",
    "OWNER",
    "SUPERSEDED_BY",
)

DEFAULT_TYPE = "note"
DEFAULT_DOMAIN = "inbox"
FOLDER_MIME = "application/vnd.google-apps.folder"
GOOGLE_APPS_PREFIX = "application/vnd.google-apps."


@dataclass(frozen=True)
class Link:
    """A body wikilink target (`[[Target]]`, `[[Target|label]]`, `[[Target#H]]` all -> Target)."""

    target: str
    count: int


@dataclass(frozen=True)
class GenericRelation:
    """A non-whitelisted `relations:` key: stored as `:RELATES {kind}` so nobody can inject
    arbitrary relationship types."""

    kind: str
    target: str


@dataclass
class ParsedNote:
    """Everything the graph needs from one note, and nothing of its body."""

    title: str
    type: str = DEFAULT_TYPE
    slug: str = ""
    aliases: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)  # lowercased, no '#'
    summary: str = ""  # <= 300 chars (explicit) or <= 280 (auto)
    summary_source: str = ""  # "explicit" | "auto" | "" (nothing to summarise)
    status: str | None = None
    owner: str | None = None  # target name of `owner:` (also present as relations["OWNER"])
    created: str | None = None  # ISO string as written
    domain: str = DEFAULT_DOMAIN  # frontmatter `domain:`, else folder chain, else "inbox"
    relations: dict[str, list[str]] = field(default_factory=dict)  # whitelisted type -> targets
    generic_relations: list[GenericRelation] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)  # order of first appearance
    parse_error: str | None = None  # broken frontmatter etc.: note is still indexed (untyped)
    metadata_only: bool = False  # > 1 MB, or a Google-native Doc/Sheet: no body-derived fields
    private: bool = False  # `visibility: private`: the indexer must not index this note at all
    domain_unsure: bool = False  # a declared domain may not have been honoured (TASK-231)
    warnings: list[str] = field(default_factory=list)
    # TASK-218 (indexer v2 only):
    broken: bool = False  # the frontmatter did not parse: none of it was used
    schema: list[str] = field(default_factory=list)  # findings to record (field and key names only)
    maturity: str | None = None
    volatility: str | None = None
    # BRAIN-ABSTRACT (read under indexer v2; used only with BRAIN_ABSTRACT=1)
    abstract: str = ""
    topics: list[str] = field(default_factory=list)
    abstract_body: str = ""
    abstract_problems: list[str] = field(default_factory=list)
    verified_at: str | None = None
    review_after: str | None = None


@dataclass
class DriveFile:
    """Drive's metadata for one file or folder (a `files` resource, or a `changes` entry)."""

    drive_id: str
    name: str
    mime_type: str
    parents: list[str] = field(default_factory=list)
    md5: str | None = None  # absent for Google-native files and folders
    size: int | None = None
    modified_time: str | None = None  # RFC 3339 as Drive returns it
    created_time: str | None = None
    web_url: str | None = None
    trashed: bool = False
    last_modifying_user: str | None = None  # display name, for hub #brain-updates events
    # the last edit was made with this process's own sign-in (the service account the librarian writes with)
    mine: bool = False
    # Filled in by the indexer from its folder cache (not from Drive):
    path: str | None = None  # path under the brain root including the file name
    folder_id: str | None = None  # the immediate parent inside the brain

    @property
    def is_folder(self) -> bool:
        return self.mime_type == FOLDER_MIME

    @property
    def is_markdown(self) -> bool:
        return not self.trashed and self.name.lower().endswith(".md") and not self.is_folder

    @property
    def is_google_native(self) -> bool:
        return self.mime_type.startswith(GOOGLE_APPS_PREFIX) and not self.is_folder
