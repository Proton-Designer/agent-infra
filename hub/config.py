"""Hub settings, read from HUB_* environment variables (see .env.example)."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="HUB_", env_file=".env", extra="ignore")

    host: str = "127.0.0.1"
    port: int = 8700
    db_path: str = "data/hub.db"
    log_level: str = "INFO"


def get_settings() -> Settings:
    return Settings()
