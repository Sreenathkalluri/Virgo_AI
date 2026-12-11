"""Trusted integration declarations consumed by shared PMS services."""
from dataclasses import dataclass


@dataclass(frozen=True)
class IntegrationCapabilities:
    display_name: str
    token_env: str
    resources: tuple[str, ...]
    reconcile_groups: tuple[tuple[int, tuple[str, ...]], ...] = ()
    reconcile_env: str = "PMS_RECONCILE_SECONDS"
    reconcile_default: int = 300
    reconcile_minimum: int = 30
    webhooks: bool = False
    stream_env: str | None = None
    provider_availability: bool = False
    operational_occupancy: bool = False
    daily_provider_report: bool = False
    booked_night_lookup: bool = False
    queued_snapshots: bool = False
    bounded_stays: bool = False
    extended_reservation_cache: bool = False
    incremental_until_expiry: bool = False
    retry_snapshot_pages: bool = False
    unique_snapshot_pages: bool = False
    atomic_incremental_resources: frozenset[str] = frozenset()
    snapshot_error_overlap: str = "overlapping_provider_pages"


@dataclass(frozen=True)
class FinancialFact:
    reportable: bool
    room_revenue: bool = False
    negative_category: str | None = None
