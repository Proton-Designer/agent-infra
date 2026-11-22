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
    wake_enabled: bool = True  # the wake dispatcher (docs/20 §8); caps always apply
    wake_timezone: str = "UTC"  # default zone for quiet_hours without a `tz`
    reaper_interval_s: float = 60  # 0 disables the reaper loop
    # Extra Host names accepted on /mcp besides loopback (DNS-rebinding protection), e.g. the
    # Tailscale Serve host. Comma-separated in HUB_MCP_ALLOWED_HOSTS; host names only, no scheme.
    # brain-mcp base URL and the file holding the brain SERVICE token: after a token/agent revoke the
    # hub tells brain-mcp to drop its introspection cache. Empty = off (cache TTL is 60 s).
    brain_mcp_url: str = ""
    brain_service_token_file: str = ""
    mcp_allowed_hosts: Annotated[list[str], NoDecode] = []
    # HTTP wakes (ntfy / routine) are admin-configured and limited to these: host names allowed as
    # targets and Keychain item names a routine wake may read. Empty (default) = no HTTP wakes.
    wake_http_hosts: Annotated[list[str], NoDecode] = []
    wake_secret_items: Annotated[list[str], NoDecode] = []

    @field_validator("mcp_allowed_hosts", "wake_http_hosts", "wake_secret_items", mode="before")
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
