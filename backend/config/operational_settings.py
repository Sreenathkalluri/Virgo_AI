"""Validated environment settings for operational limits."""
import os
import re
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class OperationalSettings(BaseModel):
    model_config = ConfigDict(frozen=True)
    PMS_CACHE_TTL_SECONDS: int = Field(21600, ge=600)
    PMS_CACHE_FRESH_SECONDS: int = Field(900, ge=60)
    PMS_MEWS_RESERVATION_TTL_SECONDS: int = Field(172800, ge=1)
    PMS_SNAPSHOT_IDLE_TTL_SECONDS: int = Field(172800, ge=600)
    PMS_WEBHOOK_HEADER: str = "X-PMS-Webhook-Secret"
    API_BODY_LIMIT_BYTES: int = Field(65536, ge=1024, le=1048576)
    PMS_EVENT_CLAIM_BATCH: int = Field(10, ge=1, le=100)
    PMS_EVENT_CLAIM_LEASE_SECONDS: int = Field(300, ge=120, le=3600)
    PMS_EVENT_MAX_ATTEMPTS: int = Field(8, ge=1, le=100)
    PMS_EVENT_RETENTION_DAYS: int = Field(30, ge=1, le=3650)
    PMS_EVENT_FAILED_RETENTION_DAYS: int = Field(90, ge=1, le=3650)
    PMS_EVENT_CLEANUP_BATCH: int = Field(250, ge=1, le=5000)
    PMS_EVENT_DEBOUNCE_SECONDS: int = Field(0, ge=0, le=30)
    PMS_EVENT_WORKER_CONCURRENCY: int = Field(4, ge=1, le=64)
    PMS_EVENT_POLL_SECONDS: float = Field(1, ge=0.25, le=60)
    PMS_SNAPSHOT_POLL_SECONDS: float = Field(5, ge=1, le=120)
    PMS_AVAILABILITY_POLL_SECONDS: float = Field(1, ge=0.25, le=60)
    PMS_AVAILABILITY_BACKFILL_SECONDS: float = Field(15, ge=1, le=120)
    PMS_DASHBOARD_WARM_SECONDS: float = Field(2, ge=0.5, le=120)
    PMS_RECONCILE_OVERLAP_SECONDS: int = Field(120, ge=0, le=3600)
    PMS_RECONCILE_CONCURRENCY: int = Field(2, ge=1, le=16)
    PMS_DB_POOL_SIZE: int = Field(8, ge=1, le=64)
    PMS_DB_POOL_TIMEOUT_SECONDS: float = Field(5, ge=0.25, le=60)
    AUTH_DB_POOL_SIZE: int = Field(8, ge=1, le=64)
    AUTH_DB_POOL_TIMEOUT_SECONDS: float = Field(5, ge=0.25, le=60)
    PMS_MEWS_PAGE_SIZE: int = Field(1000, ge=1, le=1000)
    PMS_PROVIDER_TRANSIENT_RETRIES: int = Field(3, ge=0, le=6)
    PMS_PROVIDER_RATE_LIMIT_RETRIES: int = Field(4, ge=0, le=8)
    PMS_PROVIDER_RATE_LIMIT_BUDGET_SECONDS: int = Field(180, ge=0, le=180)
    APP_SESSION_SECONDS: int = Field(28800, ge=60, le=604800)
    API_PUBLIC_REQUESTS_PER_MINUTE: int = Field(900, ge=1)
    API_WEBHOOK_REQUESTS_PER_MINUTE: int = Field(600, ge=1)
    API_CREDENTIAL_REQUESTS_PER_MINUTE: int = Field(60, ge=1)
    API_CHAT_REQUESTS_PER_MINUTE: int = Field(24, ge=1)
    API_SYNC_REQUESTS_PER_MINUTE: int = Field(12, ge=1)
    API_INTEGRATION_REQUESTS_PER_MINUTE: int = Field(12, ge=1)
    API_SESSION_REQUESTS_PER_MINUTE: int = Field(240, ge=1)
    CHAT_PROVIDER_TIMEOUT_SECONDS: int = Field(30, ge=5, le=90)
    CHAT_MAX_ROUNDS: int = Field(4, ge=1, le=20)
    CHAT_MAX_TOOL_CALLS: int = Field(10, ge=1, le=100)
    EMBEDDING_DIMENSIONS: Literal[1536] = 1536
    EMBEDDING_MODEL: str = Field("text-embedding-3-small", min_length=1, max_length=128)

    @model_validator(mode="after")
    def check_retention(self):
        if self.PMS_CACHE_FRESH_SECONDS >= self.PMS_CACHE_TTL_SECONDS:
            raise ValueError("PMS cache freshness must be shorter than retention")
        return self

    @field_validator("EMBEDDING_DIMENSIONS", mode="before")
    @classmethod
    def parse_dimensions(cls, value):
        return int(value)

    @field_validator("PMS_WEBHOOK_HEADER")
    @classmethod
    def validate_header(cls, value):
        if not re.fullmatch(r"X-[A-Za-z0-9-]{1,80}", value, re.IGNORECASE):
            raise ValueError("expected a custom HTTP header")
        return value


@lru_cache(maxsize=8)
def _parse(values):
    return OperationalSettings.model_validate(dict(values))


def operational_settings() -> OperationalSettings:
    return _parse(tuple((key, os.environ[key]) for key in OperationalSettings.model_fields
                        if key in os.environ))
