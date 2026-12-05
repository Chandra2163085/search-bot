import logging
import time as system_time
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet
from pydantic import Field, HttpUrl, PositiveFloat, PositiveInt, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def utcnow():
    return datetime.now(UTC)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    database_url: SecretStr
    data_dir: Path
    checkpoint_path: Path | None = None
    checkpoint_dsn: SecretStr = SecretStr("")
    fernet_key: SecretStr = SecretStr("")
    digest_timezone: str
    digest_search_at: time
    digest_delivery_at: time
    discovery_timeout: PositiveFloat
    message_timeout: PositiveFloat
    delivery_attempts: PositiveInt
    delivery_retry_seconds: PositiveFloat
    gemini_api_key: SecretStr = SecretStr("")
    gemini_model: str = ""
    gemini_api_base_url: HttpUrl | None = None
    public_source_timeout: PositiveFloat
    tech_news_feed_urls: list[HttpUrl]
    greenhouse_job_boards: dict[str, HttpUrl]
    lever_job_boards: dict[str, HttpUrl] = {}
    ashby_job_boards: dict[str, HttpUrl] = {}
    search_provider: Literal["none", "brave"] = "none"
    min_job_match_score: float = Field(default=0.5, ge=0, le=1)
    search_api_key: SecretStr = SecretStr("")
    ai_news_keywords: list[str] = [
        "ai", "artificial intelligence", "machine learning", "deep learning",
        "language model", "llm", "llms", "generative ai", "neural network",
        "openai", "chatgpt", "claude", "gemini", "deepmind", "diffusion model",
    ]
    ai_news_exclude_keywords: list[str] = []
    smtp_host: str = ""
    smtp_port: PositiveInt
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_from: str = ""
    smtp_starttls: bool
    browser_headless: bool
    browser_timeout_ms: PositiveInt
    browser_session_ttl: PositiveInt
    browser_session_limit: PositiveInt
    application_round_limit: PositiveInt
    application_allowed_hosts: list[str]

    @field_validator("gemini_api_base_url")
    @classmethod
    def validate_provider_endpoint(cls, value):
        if value and (value.scheme != "https" or value.username or value.password
                      or value.query or value.fragment):
            raise ValueError("Provider endpoints must be HTTPS URLs without credentials, query strings or fragments.")
        return value

    @model_validator(mode="after")
    def validate_settings(self):
        self.zone
        public_urls = [
            *self.tech_news_feed_urls, *self.greenhouse_job_boards.values(),
            *self.lever_job_boards.values(), *self.ashby_job_boards.values(),
        ]
        if any(url.scheme != "https" or url.username or url.password for url in public_urls):
            raise ValueError("Public sources must use HTTPS without credentials.")
        times = (self.digest_search_at, self.digest_delivery_at)
        if any(clock.tzinfo or clock.second or clock.microsecond for clock in times) or times[0] >= times[1]:
            raise ValueError("Digest search and delivery require ascending local HH:MM times.")
        if self.smtp_port > 65535:
            raise ValueError("SMTP_PORT exceeds 65535.")
        return self

    @property
    def zone(self):
        return ZoneInfo(self.digest_timezone)

    def require(self, *names):
        missing = []
        for name in names:
            value = getattr(self, name)
            if isinstance(value, SecretStr):
                value = value.get_secret_value()
            if not value:
                missing.append(name.upper())
        if missing:
            raise ValueError("Missing settings: " + ", ".join(missing))

    def cipher(self):
        self.require("fernet_key")
        return Fernet(self.fernet_key.get_secret_value())


def configure_logging():
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for namespace in ("httpx", "httpcore", "apscheduler", "sqlalchemy",
                      "pypdf", "langgraph", "langsmith", "urllib3", "playwright"):
        logging.getLogger(namespace).setLevel(logging.CRITICAL + 1)
    logging.Formatter.converter = system_time.gmtime

