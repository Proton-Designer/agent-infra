"""brain-mcp settings from BRAIN_* environment variables (see .env.example)."""

from __future__ import annotations

import ipaddress
from typing import Annotated, Literal

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def _read_secret(path: str) -> str:
    """O_NOFOLLOW + fstat reader (regular file, ours, no group/other access; Docker secrets exempt)."""
    from pathlib import Path

    from brain.auth import read_private_file

    text = read_private_file(Path(path).expanduser())
    if not text:
        raise ValueError("a secret file is missing or empty")  # no path in the message
    return text.strip()


class BrainMcpSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="BRAIN_", env_file=".env", extra="ignore")

    host: str = "127.0.0.1"
    port: int = 8710
    hub_url: str = "http://127.0.0.1:8700"
    service_token: SecretStr = SecretStr("")  # the brain service's own hub token (auth:introspect)
    service_token_file: str = ""  # or a Docker secret file holding it
    neo4j_uri: str = "bolt://127.0.0.1:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: SecretStr = SecretStr("")
    neo4j_password_file: str = ""  # a 0600 file (native prod) or Docker secret holding it
    neo4j_database: str | None = None
    mcp_allowed_hosts: Annotated[list[str], NoDecode] = []
    # Hybrid search (Phase 5): the QUERY text is embedded by a local Ollama; off = text search only.
    embeddings: str = "off"
    embed_model: str = "nomic-embed-text"
    ollama_url: str = "http://127.0.0.1:11434"
    # TASK-220: serve the Brain INDEX (tool brain_index and GET /index). Off = the tools of v1, nothing else.
    index_note: bool = False
    index_max_tokens: int = 1500  # one budget for the whole index, all domains together
    # read_note reads Drive live. Credentials: the service account key (BRAIN_GOOGLE_SA_KEY_FILE, same
    # as the indexer's) or, failing that, the OAuth token from `brain auth`. Neither = read_note says so.
    google_sa_key_file: str = "~/.config/agent-infra/google-service-account.json"
    # TASK-216 (default off = v1 behaviour): capped, paged tool output; and a local usage log for `brain doctor`
    budgets: bool = False
    usage_log: bool = False
    # TASK-245: extra refusals on every Brain write (read by the writer processes, not by this server)
    write_guards: bool = False
    usage_db: str = "data/brain-usage.db"
    # TASK-219: "v1" = full-text/vector search as before; "hybrid" = exact + BM25 (+ vector) with priors (brain/search.py)
    search: Literal["v1", "hybrid"] = "v1"
    # W2-17: personalized PageRank as one more ranker of the v2 search. Off until the eval gate passes.
    ppr: bool = False
    # BRAIN_ABSTRACT_TEXT: the v2 search's BM25 also reads abstract/topics (never shown in a hit: `summary` still is). Off: they
    # reach search only through the vectors, which the indexer builds with them under BRAIN_ABSTRACT.
    abstract_text: bool = False
    # TASK-246 (BRAIN_PROPOSALS, default off): propose_edit / list_proposals; the file is BRAIN_PROPOSALS_DB or beside the state db
    proposals: bool = False
    state_path: str = (
        "data/indexer.db"  # BRAIN_STATE_PATH, as the indexer's: read only, for findings
    )

    # TASK-236: the owner console's health, findings, usage and eval views (service token, loopback only). Off = no such routes.
    admin_views: bool = False
    # the nightly's fixed questions (YAML as brain/eval/questions.py reads it). It names notes: data folder only, never git
    eval_questions: str = "data/brain-eval/questions.yaml"
    # item 30: with the company link on, the console's Brain page asks him "offer / keep back" for each marked note
    company_link: bool = False
    company_answers: str = "data/company-answers.json"
    eval_report: str = (
        "data/brain-eval/report.json"  # where the last `brain.eval run --out` wrote its numbers
    )

    @field_validator("mcp_allowed_hosts", mode="before")
    @classmethod
    def _split(cls, v: object) -> object:
        if isinstance(v, str):
            return [h.strip() for h in v.split(",") if h.strip()]
        return v

    @field_validator("host")
    @classmethod
    def _loopback_only(cls, v: str) -> str:
        """CLAUDE.md: bind 127.0.0.1 only; Tailscale Serve / tunnel expose it."""
        if v == "localhost":
            return v
        try:
            if ipaddress.ip_address(v).is_loopback:
                return v
        except ValueError:
            pass
        raise ValueError(f"BRAIN_HOST must be a loopback address, got {v!r}")

    def service_secret(self) -> str:
        if self.service_token_file:
            return _read_secret(self.service_token_file)
        return self.service_token.get_secret_value()

    def neo4j_secret(self) -> str:
        if self.neo4j_password_file:
            return _read_secret(self.neo4j_password_file)
        return self.neo4j_password.get_secret_value()
