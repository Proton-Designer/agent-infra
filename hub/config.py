"""Hub settings, read from HUB_* environment variables (see .env.example)."""

import ipaddress
from typing import Annotated

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="HUB_", env_file=".env", extra="ignore")

    host: str = "127.0.0.1"
    port: int = 8700
    db_path: str = "data/hub.db"
    log_level: str = "INFO"
    # Tailscale login (e.g. ayman@example.com) trusted as the owner on the dashboard when
    # Tailscale Serve forwards it. Empty = header auth off (cookie login only).
    owner_tailscale_login: str = ""
    reaper_interval_s: float = 60  # 0 disables the reaper loop
    # Extra Host names accepted on /mcp besides loopback (DNS-rebinding protection), e.g. the
    # Tailscale Serve host. Comma-separated in HUB_MCP_ALLOWED_HOSTS; host names only, no scheme.
    mcp_allowed_hosts: Annotated[list[str], NoDecode] = []

    @field_validator("mcp_allowed_hosts", mode="before")
    @classmethod
    def _split_hosts(cls, v: object) -> object:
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
        raise ValueError(f"HUB_HOST must be a loopback address, got {v!r}")


def get_settings() -> Settings:
    return Settings()
