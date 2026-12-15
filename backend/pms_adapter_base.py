"""Provider transport and normalization shared by PMS adapters."""
from abc import ABC, abstractmethod
from contextvars import ContextVar
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import logging
from hmac import compare_digest
import re
from threading import Lock
from time import monotonic, sleep
from weakref import WeakKeyDictionary
from urllib.parse import urlsplit

import httpx

from mews import retry_delay
from pms_config import PMSError
from pms_capabilities import FinancialFact, IntegrationCapabilities


logger = logging.getLogger(__name__)

provider_requests = ContextVar('provider_requests', default=None)
provider_fetch_results = ContextVar('provider_fetch_results', default=None)


def identifier(value):
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        value = str(value)
        if value and len(value) <= 160 and value.isascii() and all(c.isalnum() or c in "-_." for c in value):
            return value
    raise PMSError("invalid_provider_identifier")


def customer_contact(*, names, email, phone):
    """Select displayable contact fields from a single provider record."""
    def clean(value):
        return " ".join(value.split())[:254] if isinstance(value, str) else ""

    return {
        "name": " ".join(filter(None, map(clean, names)))[:254] or None,
        "email": clean(email) or None,
        "phone": clean(phone) or None,
    }


def code(value):
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        return value
    raise PMSError("invalid_provider_status")


def timestamp(value, zone=timezone.utc):
    if value is None:
        return None
    try:
        result = datetime.fromisoformat(value)
        return result if result.tzinfo else result.replace(tzinfo=zone)
    except (ValueError, TypeError):
        raise PMSError("invalid_provider_timestamp") from None


def money(value):
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and abs(amount) < Decimal("1e18"):
            return str(amount)
    except InvalidOperation:
        pass
    raise PMSError("invalid_provider_amount")


class PMSAdapter(ABC):
    retry_rate_limited_pages = False
    capabilities: IntegrationCapabilities
    incremental_resources: frozenset[str] = frozenset()
    public_reservation_statuses = frozenset({
        "confirmed", "canceled", "checked_in", "checked_out", "no_show", "not_confirmed", "unspecified",
    })

    @staticmethod
    def room_stay_active(stay):
        return not stay.get("canceled")

    def stream_packets(self):
        raise NotImplementedError

    @staticmethod
    def availability_source():
        return "provider_availability"

    @staticmethod
    def availability_window_missing(error):
        return str(error) == "provider_http_400"

    def snapshot_coverage(self, entity):
        return {}

    @staticmethod
    def reservation_class(row):
        return row.get("reservation_class", "other")

    @staticmethod
    def financial_fact(entity, row):
        return FinancialFact(bool(row.get("reportable", True)), bool(row.get("room_revenue")),
                             row.get("negative_category"))

    @staticmethod
    def financial_basis(entity):
        return "normalized_payments" if entity == "payments" else "normalized_revenue"

    @classmethod
    def cached_endpoint(cls, entity, tool, metadata):
        return None

    def __init__(self, prop, http):
        self.prop = prop
        self.http = http

    @staticmethod
    def verify_webhook(prop, supplied_secret):
        if not prop.webhook_env or not supplied_secret:
            return False
        try:
            expected = prop.secret(prop.webhook_env)
        except PMSError:
            return False
        return compare_digest(supplied_secret.encode(), expected.encode())

    @staticmethod
    def webhook_source(event):
        raise NotImplementedError

    @staticmethod
    def webhook_observations(event, changes):
        return []

    @staticmethod
    def webhook_changes(event):
        raise NotImplementedError

    def request(self, method, url, **kwargs):
        path = urlsplit(url).path
        endpoint = f"{method} {path}"
        trace = provider_requests.get()
        if trace is not None:
            trace.add(endpoint)
        results = provider_fetch_results.get()
        succeeded = False
        started = monotonic() if logger.isEnabledFor(logging.DEBUG) else None
        try:
            payload = self._request_with_backoff(method, url, **kwargs)
            succeeded = payload.get("success") is not False
            return payload
        finally:
            # Provider adapters send IDs and credentials in parameters or bodies.
            if results is not None:
                results.setdefault(endpoint, set()).add(succeeded)
            if started is not None:
                logger.debug("PMS API request finished", extra={
                    "provider": self.prop.provider, "property_id": self.prop.id,
                    "api_endpoint": endpoint, "duration_ms": round((monotonic() - started) * 1000),
                    "api_succeeded": succeeded,
                })

    def _request_with_backoff(self, method, url, **kwargs):
        retries = 4 if self.retry_rate_limited_pages else 0
        wait_budget = 180
        for attempt in range(retries + 1):
            try:
                return self._request(method, url, **kwargs)
            except PMSError as exc:
                if str(exc) != "provider_rate_limited" or attempt == retries:
                    raise
                delay = self.retry_after(self.http)
                if delay > wait_budget:
                    raise
                sleep(delay)
                wait_budget -= delay

    def _request(self, method, url, **kwargs):
        for attempt in range(4):
            self.before_request()
            delay = 2 ** attempt
            try:
                with self.http.stream(method, url, follow_redirects=False, **kwargs) as response:
                    if response.status_code == 429:
                        self.on_rate_limit(response.headers.get("Retry-After"))
                    if response.status_code == 408 or response.status_code >= 500:
                        delay = retry_delay(response.headers.get("Retry-After"), delay)
                    elif not response.is_success:
                        raise PMSError("provider_http_" + str(response.status_code))
                    else:
                        body = bytearray()
                        for chunk in response.iter_bytes():
                            body.extend(chunk)
                            if len(body) > 10_000_000:
                                raise PMSError("provider_response_too_large")
                        payload = json.loads(body, parse_float=Decimal)
                        if not isinstance(payload, dict):
                            raise PMSError("invalid_provider_response")
                        return payload
            except (httpx.RequestError, ValueError):
                pass
            if attempt < 3 and delay <= 60:
                sleep(delay)
            else:
                break
        raise PMSError("provider_retry_exhausted")

    _rate_lock = Lock()
    _retry_at = WeakKeyDictionary()

    @classmethod
    def retry_after(cls, http):
        if http is None:
            return 0
        with cls._rate_lock:
            return max(0, cls._retry_at.get(http, 0) - monotonic())

    def before_request(self):
        if self.retry_after(self.http):
            raise PMSError("provider_rate_limited")

    def on_rate_limit(self, retry_after):
        deadline = monotonic() + max(1, retry_delay(retry_after, 60))
        with self._rate_lock:
            self._retry_at[self.http] = max(deadline, self._retry_at.get(self.http, 0))
        raise PMSError("provider_rate_limited")

    @abstractmethod
    def validate_connection(self): ...

    @abstractmethod
    def fetch_initial_data(self, entity): ...

    @abstractmethod
    def fetch_record(self, entity, record_id): ...

    def fetch_customer_contact(self, record_id):
        raise PMSError("customer_contact_unsupported")

    def utc(self, value):
        value = timestamp(value, self.prop.timezone)
        return value.astimezone(timezone.utc).isoformat() if value else None

    def base_record(self, entity, record_id, status=None, created=None, updated=None):
        return dict(property_id=self.prop.id, pms=self.prop.provider, entity=entity,
                    id=identifier(record_id), status=code(status), created_at=self.utc(created), updated_at=self.utc(updated))

    def checked(self, record, source_field):
        if not isinstance(record, dict):
            raise PMSError("invalid_provider_record")
        if source_field in record and str(record[source_field]) != self.prop.source_id:
            raise PMSError("provider_property_mismatch")
        return record

    def local_date(self, value):
        parsed = timestamp(value, self.prop.timezone)
        return parsed.astimezone(self.prop.timezone).date().isoformat() if parsed else None
