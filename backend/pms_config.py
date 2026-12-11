"""Property scope and secret references for the live PMS layer."""
import json
import os
import re
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from pms_resources import RESOURCES
from runtime_config import property_secret

ENTITIES = tuple(RESOURCES)


class PMSError(Exception):
    """A sanitized integration failure suitable for status responses."""


@dataclass(frozen=True)
class Property:
    id: str
    provider: str
    source_id: str
    name: str
    timezone: ZoneInfo
    emails: frozenset[str]
    token_env: str
    service_ids: tuple[str, ...] = ()
    history_from: date = date(2024, 1, 1)
    webhook_env: str = ""
    room_ids: frozenset[str] = field(default_factory=frozenset)
    reservation_future_days: int = 366
    room_availability_service_id: str | None = None
    financial_history_from: date | None = None
    reconcile_seconds: int | None = None

    def history_start(self, entity):
        if RESOURCES[entity].financial and self.financial_history_from is not None:
            return self.financial_history_from
        return self.history_from

    def secret(self, variable):
        value = property_secret(variable)
        if not value or any(char in value for char in "\r\n"):
            raise PMSError("missing_or_invalid_credentials")
        return value


@lru_cache(maxsize=1)
def properties():
    from pms_adapters import ADAPTERS, capabilities

    try:
        settings = json.loads(os.getenv("PMS_PROPERTIES", "{}"))
        result = {}
        for key, row in settings.items():
            if row.get("enabled", True) is False:
                continue
            provider = row["provider"]
            if not re.fullmatch(r"[\w-]{1,100}", key, re.ASCII) or provider not in ADAPTERS:
                raise ValueError()
            spec = capabilities(provider)
            source_id = row["source_id"]
            emails = frozenset(email.lower() for email in row.get("emails", []))
            services = tuple(row.get("service_ids", ()))
            if not isinstance(source_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", source_id):
                raise ValueError()
            future_days = row.get("reservation_future_days", 366)
            if type(future_days) is not int or not 1 <= future_days <= 366:
                raise ValueError()
            room_service = row.get("room_availability_service_id")
            if room_service is not None and (
                not spec.provider_availability or not isinstance(room_service, str)
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", room_service)
                or services and room_service not in services
            ):
                raise ValueError()
            interval = row.get("reconcile_seconds")
            if interval is not None and (type(interval) is not int or interval < 30):
                raise ValueError()
            result[key] = Property(
                key, provider, source_id, row.get("name", key), ZoneInfo(row["timezone"]), emails,
                row.get("token_env", spec.token_env),
                services, date.fromisoformat(row.get("history_from", "2024-01-01")),
                row.get("webhook_env", ""), frozenset(row.get("room_ids", ())), future_days, room_service,
                date.fromisoformat(row["financial_history_from"]) if "financial_history_from" in row else None,
                interval,
            )
        if len({(item.provider, item.source_id) for item in result.values()}) != len(result):
            raise ValueError()
        return result
    except (ValueError, TypeError, AttributeError, KeyError):
        raise PMSError("invalid_property_configuration") from None


def authorized_property(property_id, user):
    prop = properties().get(property_id)
    if not prop or user["email"].lower() not in prop.emails:
        raise HTTPException(404, "PMS property not found.")
    return prop
