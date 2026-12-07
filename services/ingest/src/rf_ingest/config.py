"""Configuration from environment variables, validated at startup (D27).

A missing or malformed variable stops the process immediately with a clear error ("fail fast").
SecretStr keeps credentials out of logs and reprs.
"""

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from rf_common.events import DEFAULT_FREQ_TOLERANCE_MHZ


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="INGEST_", extra="ignore")

    # e.g. postgresql+asyncpg://ingest:<password>@postgres:5432/ingest_db
    database_url: SecretStr
    # e.g. amqp://rf:<password>@rabbitmq:5672/
    rabbitmq_url: SecretStr

    rules_file: Path = Path("/app/config/rules.yaml")

    log_json: bool = True
    log_level: str = "INFO"

    # --- Rule evaluation / time semantics (D12, D14) ---
    freq_tolerance_mhz: float = Field(default=DEFAULT_FREQ_TOLERANCE_MHZ, gt=0)
    # A gap larger than this between consecutive matches resets a pending condition,
    # so two short bursts can't add up to one "persistent" signal.
    max_gap_s: float = Field(default=5.0, gt=0)
    # Observations older than this (vs the newest event time seen for the signal) are stored
    # but do not affect condition state.
    allowed_lateness_s: float = Field(default=30.0, ge=0)
    # Reject timestamps further than this in the future (broken sensor clocks).
    max_future_skew_s: float = Field(default=60.0, ge=0)


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # values come from the environment
