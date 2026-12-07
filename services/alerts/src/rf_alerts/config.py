"""Configuration from environment variables, validated at startup (D27)."""

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from rf_common.events import DEFAULT_FREQ_TOLERANCE_MHZ


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ALERTS_", extra="ignore")

    # e.g. postgresql+asyncpg://alerts:<password>@postgres:5432/alerts_db
    database_url: SecretStr
    # e.g. amqp://rf:<password>@rabbitmq:5672/
    rabbitmq_url: SecretStr

    log_json: bool = True
    log_level: str = "INFO"

    # "Same signal" for dedup (D14): same rule + same sensor + |delta f| <= tolerance.
    freq_tolerance_mhz: float = Field(default=DEFAULT_FREQ_TOLERANCE_MHZ, gt=0)
    # Auto-resolve sweeper (D12):
    #   resolve when now - last_seen > resolve_after_s + allowed_lateness_s
    sweep_interval_s: float = Field(default=5.0, gt=0)
    allowed_lateness_s: float = Field(default=30.0, ge=0)
    # How many unacked messages the consumer may hold at once (RabbitMQ QoS / prefetch).
    prefetch_count: int = Field(default=20, gt=0)


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
