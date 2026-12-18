"""Settings: secrets from .env (pydantic-settings), toggles from config.yaml."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./data/ipo.db"
    family_api_token: str = ""          # JSON API (scripts): Authorization: Bearer <token>
    family_web_password: str = ""       # website login, shared by the family
    session_secret: str = ""            # signs the website login cookie
    cookie_secure: bool = True          # set false only for http://localhost development
    anthropic_api_key: str = ""
    claude_model: str = "claude-sonnet-5-5"
    demo_mode: bool = False
    config_path: str = "./config.yaml"
    log_level: str = "INFO"


class HttpConfig(BaseModel):
    user_agent: str = "IPOEstimator-private/0.1 (personal family use)"
    timeout_seconds: float = 20
    max_retries: int = 4
    backoff_base_seconds: float = 2.0
    default_min_interval_seconds: float = 5.0
    cache_dir: str = "./data/http_cache"
    respect_robots_txt: bool = True


class SourceConfig(BaseModel):
    # Which adapter class to use. Defaults to the source's own name; set it to
    # reuse a generic adapter (e.g. html_table) for several sites.
    adapter: str | None = None
    enabled: bool = False
    priority: int = 50
    min_interval_seconds: float | None = None
    cache_ttl_seconds: int = 1800
    options: dict[str, Any] = Field(default_factory=dict)


class FreshnessConfig(BaseModel):
    ipo_list_stale_after_hours: float = 12


class AppConfig(BaseModel):
    http: HttpConfig = Field(default_factory=HttpConfig)
    sources: dict[str, SourceConfig] = Field(default_factory=dict)
    freshness: FreshnessConfig = Field(default_factory=FreshnessConfig)
    schedules: dict[str, Any] = Field(default_factory=dict)

    def source(self, name: str) -> SourceConfig:
        return self.sources.get(name, SourceConfig())


def load_app_config(path: str | Path) -> AppConfig:
    p = Path(path)
    if not p.exists():
        return AppConfig()
    return AppConfig.model_validate(yaml.safe_load(p.read_text()) or {})


@lru_cache
def get_settings() -> Settings:
    return Settings()


@lru_cache
def get_app_config() -> AppConfig:
    return load_app_config(get_settings().config_path)
