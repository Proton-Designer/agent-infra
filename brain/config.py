"""Brain settings from BRAIN_* environment variables (documented in .env.example)."""

from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Annotated

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def _home(p: str) -> str:
    return str(Path(p).expanduser())


class BrainSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="BRAIN_", env_file=".env", extra="ignore")

    root_folder_id: str = ""  # Drive ID of the brain folder (from its URL)
    poll_interval_s: float = 45.0  # 30-60 per docs/10 §5
    healthz_host: str = "127.0.0.1"
    healthz_port: int = 8711
    state_path: str = "data/indexer.db"
    neo4j_uri: str = "bolt://127.0.0.1:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: SecretStr = SecretStr("")  # or neo4j_password_file (Docker secret)
    neo4j_password_file: str = ""
    # Google OAuth: client JSON is created by Ayman (NU-3); the refresh token goes to the macOS
    # Keychain (or a 0600 file), never into the repo.
    oauth_client_json: Annotated[str, NoDecode] = "~/.config/agent-infra/google-oauth-client.json"
    token_file: Annotated[str, NoDecode] = "~/.config/agent-infra/brain-token.json"
    # Google service account key (preferred; no consent screen, no expiring refresh token). Used when the
    # file exists and is non-empty: must be a 0600 regular file owned by us. The brain folder must be
    # SHARED with the service account's email (Viewer): it sees only what is shared with it.
    google_sa_key_file: Annotated[str, NoDecode] = (
        "~/.config/agent-infra/google-service-account.json"
    )
    keychain_service: str = "agent-infra-brain"
    keychain_account: str = "google-drive"
    # Hybrid search (Phase 5): off (default: text search only) | ollama. Only title, aliases, tags and the
    # explicit summary are ever embedded, never the body, and only by a LOCAL Ollama.
    embeddings: str = "off"
    embed_model: str = "nomic-embed-text"
    ollama_url: str = "http://127.0.0.1:11434"
    # Optional way into the hub (brain/events.py). Empty = off.
    hub_url: str = ""
    hub_token_file: str = ""
    report_changes: bool = False  # on: how many notes a batch changed goes to the hub, which calls a librarian pass early

    @field_validator("oauth_client_json", "token_file", "google_sa_key_file")
    @classmethod
    def _expand(cls, v: str) -> str:
        return _home(v)

    # TASK-218: strict frontmatter, findings, tombstones, collision-safe aliases (default off = v1). Switching rebuilds.
    indexer_v2: bool = False
    # TASK-226: zero-LLM health checks over metadata, written to the findings table (default off)
    detectors: bool = False
    # BRAIN_ABSTRACT (needs BRAIN_INDEXER_V2): index the librarian's abstract/topics header fields; switching rebuilds
    company_link: bool = False  # item 30: `brain company-pointers` (BRAIN_COMPANY_LINK)
    company_answers: str = (
        "data/company-answers.json"  # his "offer / keep back" per note (brain company-decide)
    )
    abstract: bool = False
    usage_db: str = (
        "data/brain-usage.db"  # brain-mcp's usage log: a note that goes away is forgotten there too
    )
    # TASK-239: `brain nightly` (rebuild diff, all detectors, one scorecard row, trend notices). Off = it does nothing.
    nightly: bool = False
    # BRAIN_REFILL: the graph was emptied (brain/refill.py). practice = say it; on = rebuild from Drive, once a day at most; off
    refill: str = "practice"

    @field_validator("refill")
    @classmethod
    def _refill_mode(cls, v: str) -> str:
        v = v or "practice"
        if v not in ("off", "practice", "on"):
            raise ValueError("BRAIN_REFILL must be off, practice or on")
        return v

    @field_validator("embeddings")
    @classmethod
    def _embeddings_mode(cls, v: str) -> str:
        if v not in ("off", "ollama"):
            raise ValueError("BRAIN_EMBEDDINGS must be off or ollama")
        return v

    @field_validator("ollama_url")
    @classmethod
    def _ollama_local(cls, v: str) -> str:
        from brain.embed import loopback_url

        return loopback_url(v)

    @field_validator("healthz_host")
    @classmethod
    def _loopback_only(cls, v: str) -> str:
        """CLAUDE.md: bind 127.0.0.1 only."""
        if v == "localhost":
            return v
        try:
            if ipaddress.ip_address(v).is_loopback:
                return v
        except ValueError:
            pass
        raise ValueError(f"BRAIN_HEALTHZ_HOST must be a loopback address, got {v!r}")

    @field_validator("poll_interval_s")
    @classmethod
    def _interval(cls, v: float) -> float:
        if not 5 <= v <= 600:
            raise ValueError("BRAIN_POLL_INTERVAL_S must be between 5 and 600 seconds")
        return v

    def neo4j_secret(self) -> str:
        if self.neo4j_password_file:
            return Path(self.neo4j_password_file).read_text().strip()
        return self.neo4j_password.get_secret_value()


def get_settings() -> BrainSettings:
    return BrainSettings()
