"""Provider webhook validation and normalized refresh requests."""
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Literal


class InvalidWebhook(ValueError):
    """A sanitized validation error safe for an HTTP response."""


@dataclass(frozen=True)
class WebhookChange:
    """Provider-normalized refresh request. Property scope is assigned after verification."""

    entity: str
    record_id: str
    delivery_id: str | None = None
    deletion_hint: bool = False
    event_type: str = "record.refresh"
    occurred_at: datetime | None = None


@dataclass(frozen=True)
class IgnoredWebhook:
    classification: Literal["unknown", "unsupported"]
    fingerprint: str

    @classmethod
    def from_type(cls, classification, provider_type):
        # Preserve matching information without retaining arbitrary provider payload strings.
        return cls(classification, sha256(str(provider_type).encode()).hexdigest())
