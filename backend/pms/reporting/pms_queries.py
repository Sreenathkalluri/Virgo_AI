"""Validate and dispatch property-scoped PMS queries."""
from collections import Counter
from datetime import timedelta

from pydantic import ValidationError

from pms.providers.pms_adapters import capabilities, identifier
from pms.snapshots.pms_cache_common import now
from pms.pms_config import PMSError
from pms.reporting.pms_daily_history import read_history, read_history_batch, HISTORICAL_FIELDS
from pms.reporting.pms_query_tools import TOOLS, InventoryQuery, RecordQuery, tool_definitions
from pms.reporting.pms_reports import PMSReports
from storage.postgres_errors import StorageError


class PMSQueries(PMSReports):
    def __init__(self, cache, prop, *, allow_stale=False, dashboard=False, warm_daily=False, use_history=True,
                 cached_only=False, defer_daily=False, batch_history=False):
        self.cache = cache
        self.prop = prop
        self.allow_stale = allow_stale
        self.dashboard = dashboard
        self.warm_daily = warm_daily
        self.use_history = use_history
        self.cached_only = cached_only
        self.defer_daily = defer_daily
        self.archived_reports = {} if batch_history else None

    def history(self, name, day):
        if self.use_history:
            try:
                if self.archived_reports is not None and name in HISTORICAL_FIELDS:
                    if day not in self.archived_reports:
                        self.archived_reports[day] = read_history_batch(self.cache.store, self.prop, day)
                    return self.archived_reports[day].get(name)
                return read_history(self.cache.store, self.prop, day, name)
            except (PMSError, StorageError):
                return None
        return None

    def execute(self, name, arguments):
        daily_unfiltered = False
        try:
            if name not in TOOLS or not isinstance(arguments, dict):
                raise PMSError("invalid_tool")
            query = TOOLS[name][0].model_validate(arguments)
            if isinstance(query, InventoryQuery):
                return self.inventory(name)
            if isinstance(query, RecordQuery):
                return self.details(name, identifier(query.record_id))
            if not 0 < (query.end - query.start).days <= 366:
                raise PMSError("date_range_must_be_between_1_and_366_days")
            daily_unfiltered = (query.end - query.start).days == 1 and getattr(query, "status", None) is None
            if (self.dashboard and daily_unfiltered and name not in {"calculate_revenue", "get_payment_summary"}
                    and query.start < now().astimezone(self.prop.timezone).date()):
                archived = self.history(name, query.start)
                if archived and archived["data"]["complete"]:
                    return archived
            if name == "get_cloudbeds_dashboard":
                if (not daily_unfiltered or not capabilities(self.prop.provider).daily_provider_report
                        or query.start != now().astimezone(self.prop.timezone).date()):
                    raise PMSError("cloudbeds_dashboard_requires_current_property_date")
                return self.cache.cloudbeds_dashboard(self.prop, query.start)
            if name == "get_operational_occupancy":
                if (query.end - query.start).days != 1:
                    raise PMSError("operational_occupancy_requires_current_cloudbeds_date")
                return self.cache.operational_occupancy(self.prop, query.start)
            if name in {"calculate_revenue", "get_payment_summary"}:
                calculate = self.financial
            elif name == "get_booking_by_creation_time":
                calculate = self.booking_by_creation_time
            else:
                calculate = self.reservations
            try:
                return calculate(name, query)
            except PMSError as exc:
                if str(exc) != "cache_changed_during_read":
                    raise
                # Discard the partial calculation and retry once on a new revision.
                return calculate(name, query)
        except ValidationError:
            return {"available": False, "complete": False, "error": "invalid_tool_arguments"}
        except (PMSError, StorageError) as exc:
            if daily_unfiltered and (saved := self.history(name, query.start)) is not None:
                return saved
            error = str(exc) if isinstance(exc, PMSError) else "pms_cache_unavailable"
            return {"available": False, "complete": False, "error": error}

    def inventory(self, name):
        entity = {"get_room_inventory": "rooms", "get_guest_directory_summary": "guests",
                  "get_service_inventory": "services"}[name]
        options = {"cached_only": True} if self.cached_only else {}
        if self.warm_daily or not self.use_history:
            options["track_access"] = False
        meta, pages = self.cache.scan(self.prop, entity, allow_stale=self.allow_stale, **options)
        count = 0
        active_rooms = 0
        breakdown = Counter()
        for page in pages:
            count += len(page)
            if entity == "rooms":
                breakdown.update(row.get("status") or row.get("resource_kind") or "unspecified" for row in page)
                active_rooms += sum(row.get("active") is True for row in page)
            if entity == "services":
                breakdown.update(str(row.get("service_kind") or row.get("category_id") or "unspecified") for row in page)
        result = {"record_count": count, "data": meta}
        if breakdown:
            result["breakdown"] = dict(breakdown.most_common(30))
            result["breakdown_truncated"] = len(breakdown) > 30
        if entity == "rooms":
            result["configured_physical_rooms"] = len(self.prop.room_ids) if self.prop.room_ids else None
            if capabilities(self.prop.provider).operational_occupancy:
                result["active_rooms_reported"] = active_rooms
        return result

    def details(self, name, record_id):
        entity = "guests" if name == "get_guest_information" else "reservations"
        options = {"allow_stale": True} if self.allow_stale and capabilities(self.prop.provider).queued_snapshots else {}
        row, meta = self.cache.record(self.prop, entity, record_id, **options)
        result = {"found": bool(row), "data": meta}
        if row and entity == "reservations":
            result.update({field: row.get(field) for field in ("status", "start", "end", "actual_start", "actual_end")})
            result["linked_guest"] = bool(row.get("guest_id") or row.get("guest_ids"))
        if row and entity == "guests":
            try:
                linked_meta, pages = self.cache.scan(self.prop, "reservations", allow_stale=self.allow_stale)
                count = sum(str(item.get("guest_id")) == record_id for page in pages for item in page)
                result["booking_contact_count"] = count
                result["booking_contact_data"] = linked_meta
            except (PMSError, StorageError):
                result["booking_contact_data"] = {"available": False, "complete": False}
        return result

    def covered(self, entity, query, *, include_revision=False, summary_day=None):
        options = {"include_revision": True} if include_revision else {}
        if self.warm_daily or not self.use_history:
            options["track_access"] = False
        if self.cached_only:
            options["cached_only"] = True
        if summary_day is not None:
            options["summary_day"] = summary_day
        meta, pages = self.cache.scan(self.prop, entity, allow_stale=self.allow_stale, **options)
        configured_start = (self.prop.history_start(entity).isoformat()
                            if entity in {"payments", "financial_transactions"} else "")
        cached_start = meta.get("coverage_from", "")
        if configured_start and configured_start <= query.start.isoformat() < cached_start:
            raise PMSError(meta.get("error") or "financial_history_warming")
        if (query.start.isoformat() < max(configured_start, cached_start) or
                query.end.isoformat() > meta.get("coverage_until", "9999-12-31")):
            if capabilities(self.prop.provider).queued_snapshots and entity in {"reservations", "payments", "financial_transactions"}:
                today = now().astimezone(self.prop.timezone).date()
                days = self.prop.reservation_future_days if entity == "reservations" else 1
                if (query.start >= self.prop.history_start(entity) and query.end <= today + timedelta(days=days)
                        and self.cache.request_mews_refresh(self.prop, entity)):
                    raise PMSError(meta.get("error") or ("cache_warming" if entity == "reservations"
                                                        else "financial_history_warming"))
            raise PMSError("dates_outside_cached_provider_coverage")
        return meta, pages
