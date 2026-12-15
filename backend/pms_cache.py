"""Configure the PMS cache and expose its workflow entry points."""
from collections import OrderedDict
from datetime import datetime, timedelta
from functools import lru_cache
import hashlib
import logging
import os
from threading import Lock

import httpx

from api_dependencies import connect
from operational_settings import operational_settings
from pms_adapters import adapter_type, capabilities
from pms_cache_availability import AvailabilityCache
from pms_cache_common import encode
from pms_cache_dashboard import CloudbedsDashboardCache
from pms_cache_events import EventUpdates
from pms_cache_reads import SnapshotReads
from pms_cache_sync import SnapshotSync
from pms_config import ENTITIES, PMSError
from postgres_store import PostgresStore


class PMSCache(SnapshotReads, SnapshotSync, EventUpdates, AvailabilityCache, CloudbedsDashboardCache):
    """Share property scoping and storage across PMS cache workflows."""

    def __init__(self, store, http, ttl=21600, fresh_for=900, *, background_reads=False,
                 mews_reservation_ttl=172800):
        if not 60 <= fresh_for < ttl or ttl < 600 or mews_reservation_ttl <= 0:
            raise PMSError("invalid_cache_retention")
        self.store = store
        self.http = http
        self.ttl = ttl
        self.mews_reservation_ttl = max(ttl, mews_reservation_ttl)
        self.fresh_for = fresh_for
        self.background_reads = background_reads
        self._query_summaries = OrderedDict()
        self._summary_lock = Lock()

    def adapter(self, prop):
        return adapter_type(prop.provider)(prop, self.http)

    def snapshot_ttl(self, prop, entity):
        return self.mews_reservation_ttl if capabilities(prop.provider).extended_reservation_cache and entity == "reservations" else self.ttl

    def room_type_count(self, prop):
        key = self.key(prop, "rooms") + ":room-types"
        stored = self.store.get(key)
        if stored is not None:
            return int(stored)
        with self.store.lock(key + ":writer", timeout=60, blocking_timeout=3):
            stored = self.store.get(key)
            if stored is not None:
                return int(stored)
            count = self.adapter(prop).room_type_count()
            self.store.set(key, str(count), ttl_seconds=min(300, self.fresh_for))
            return count

    def key(self, prop, entity):
        if entity not in ENTITIES:
            raise PMSError("unsupported_entity")
        scope_parts = [prop.provider, prop.source_id, prop.service_ids, str(prop.timezone), str(prop.history_from)]
        if capabilities(prop.provider).bounded_stays and entity == "reservations" and prop.reservation_future_days != 366:
            scope_parts.append(prop.reservation_future_days)
        if entity in {"payments", "financial_transactions"} and prop.financial_history_from is not None:
            scope_parts.append(str(prop.financial_history_from))
        scope = hashlib.sha256(encode(scope_parts).encode()).hexdigest()[:24]
        return f"pms:{{{prop.id}}}:{scope}:{entity}"

    def dashboard_revision(self, prop, day):
        snapshots = [self.key(prop, entity) for entity in ENTITIES if entity != "guests"]
        values = [key + ":error" for key in snapshots]
        today = datetime.now(prop.timezone).date()
        if capabilities(prop.provider).operational_occupancy and day == today:
            values.extend((self.operational_key(prop), f"{self._dashboard_base(prop)}:{day}"))
        if capabilities(prop.provider).provider_availability and not prop.room_ids:
            night = f"{self.availability_key(prop)}:{day}:{day + timedelta(days=1)}"
            values.extend((night, night + ":error"))
        versions = self.store.dashboard_versions(snapshots, values)
        return hashlib.sha256(encode([today.isoformat(), versions]).encode()).hexdigest()


@lru_cache(maxsize=1)
def cache():
    if not any(os.getenv(name) for name in ("PMS_DATABASE_URL", "DATABASE_URL", "PGDATABASE")):
        raise PMSError("pms_cache_not_configured")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    policy = operational_settings()
    ttl = policy.PMS_CACHE_TTL_SECONDS
    fresh_for = policy.PMS_CACHE_FRESH_SECONDS
    mews_reservation_ttl = policy.PMS_MEWS_RESERVATION_TTL_SECONDS
    background_reads = os.getenv("PMS_BACKGROUND_READS", os.getenv("PMS_BACKGROUND_WORKER", "0")) == "1"
    pms_url = os.getenv("PMS_DATABASE_URL")
    migration_url = os.getenv("PMS_MIGRATION_DATABASE_URL")
    store = PostgresStore(lambda: connect(pms_url), ttl,
                          migration_connect=(lambda: connect(migration_url)) if migration_url else None)
    return PMSCache(store, httpx.Client(timeout=20, trust_env=False), ttl, fresh_for,
                    background_reads=background_reads, mews_reservation_ttl=mews_reservation_ttl)
