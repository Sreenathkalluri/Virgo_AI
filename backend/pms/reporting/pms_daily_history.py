"""Persist property-scoped daily aggregates independently of cache retention."""
import hashlib
import os
from datetime import datetime, timedelta

from psycopg.types.json import Jsonb

from pms.providers.pms_adapters import adapter_type
from pms.snapshots.pms_cache_common import encode, now
from pms.pms_config import PMSError

HISTORICAL_FIELDS = {
    "get_reservations": ("count", "by_status", "movements", "average_scheduled_stay_nights"),
    "get_booking_activity": ("count", "created_count", "modified_count", "activity_count", "activity_by_date", "by_date", "by_status"),
    "get_occupancy": ("rooms", "booked_room_nights", "unbooked_room_nights", "usable_room_nights", "booked_occupancy_percent",
                      "basis", "scope_label"),
    "calculate_revenue": ("basis", "count", "totals", "by_date", "room_revenue"),
    "get_payment_summary": ("basis", "count", "totals", "by_date", "classified_refunds"),
}
CURRENT_FIELDS = {
    "get_room_inventory": ("record_count", "configured_physical_rooms", "active_rooms_reported"),
    "get_operational_occupancy": ("housekeeping_occupied_rooms", "housekeeping_rooms_reported",
                                 "configured_rooms", "checked_in_reservations",
                                 "guests_on_checked_in_reservations", "past_checkout_reservations"),
    "get_cloudbeds_dashboard": ("metrics",),
}
MOVEMENTS = {"get_arrivals": "arrivals", "get_departures": "departures"}


def retention_days():
    try:
        days = int(os.getenv("PMS_DAILY_HISTORY_DAYS", "365"))
        if not 0 < days <= 36500:
            raise ValueError
        return days
    except ValueError:
        raise PMSError("invalid_daily_history_retention") from None


def property_scope(prop):
    # Bind durable history to the provider account and reporting timezone.
    return hashlib.sha256(encode([prop.id, prop.provider, prop.source_id, str(prop.timezone)]).encode()).hexdigest()


def collect(result, tool, public_statuses, *, archive_stale=False):
    status = result.get("data") or result.get("status") or {}
    if not status.get("available") or not (status.get("fresh") or archive_stale):
        return None
    if not status.get("complete") and tool != "get_booking_activity" and not (
        archive_stale and tool == "get_reservations"
    ):
        return None
    fields = (HISTORICAL_FIELDS | CURRENT_FIELDS)[tool]
    payload = {name: result[name] for name in fields if name in result}
    if "by_status" in payload:
        public_counts = {}
        for name, count in payload["by_status"].items():
            label = name if name in public_statuses else "unspecified"
            public_counts[label] = public_counts.get(label, 0) + count
        payload["by_status"] = public_counts
    if tool == "get_occupancy" and "booked_occupancy_percent" not in payload:
        return None
    if payload:
        payload["complete"] = bool(status.get("complete"))
        if tool == "get_booking_activity":
            payload["scope"] = status.get("scope", "reservations_in_cached_stay_coverage")
    return payload or None


def save_history(store, prop, day, observed_at, results, *, archive_stale=False):
    save_history_batch(store, prop, ((day, results),), observed_at, archive_stale=archive_stale)


def save_history_batch(store, prop, daily_reports, observed_at, *, archive_stale=False):
    public_statuses = adapter_type(prop.provider).public_reservation_statuses
    scope = property_scope(prop)
    rows = []
    for day, results in daily_reports:
        for tool, result in results.items():
            payload = collect(result, tool, public_statuses, archive_stale=archive_stale)
            if payload is None:
                continue
            status = result.get("data") or result.get("status") or {}
            source_at = (status.get("polled_through") or status.get("reconciled_at")) if archive_stale else None
            captured_at = datetime.fromisoformat(source_at) if source_at else observed_at
            rows.append((scope, day, tool, Jsonb(payload), captured_at))
    if not rows:
        return
    store.ensure_schema()
    with store.transaction() as cursor:
        cursor.executemany("""
            INSERT INTO pms_daily_metrics(property_scope, report_date, metric, payload, captured_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (property_scope, report_date, metric) DO UPDATE
            SET payload = excluded.payload, captured_at = excluded.captured_at
            WHERE (
                (excluded.payload ->> 'complete')::boolean AND NOT (pms_daily_metrics.payload ->> 'complete')::boolean
            ) OR (
                (excluded.payload ->> 'complete')::boolean = (pms_daily_metrics.payload ->> 'complete')::boolean
                AND pms_daily_metrics.captured_at < excluded.captured_at
            )
        """, rows)


def read_history(store, prop, day, tool):
    today = now().astimezone(prop.timezone).date()
    if day >= today or (today - day).days > retention_days():
        return None
    movement = MOVEMENTS.get(tool)
    metric = "get_reservations" if movement else tool
    if metric not in HISTORICAL_FIELDS:
        return None
    store.ensure_schema()
    with store.transaction() as cursor:
        cursor.execute("""
            SELECT payload, captured_at FROM pms_daily_metrics
            WHERE property_scope = %s AND report_date = %s AND metric = %s
        """, (property_scope(prop), day, metric))
        row = cursor.fetchone()
    if row is None:
        return None
    return history_result(row, day, tool)


def read_history_batch(store, prop, day):
    """Read all archived dashboard metrics in a single property-scoped query."""
    today = now().astimezone(prop.timezone).date()
    if day >= today or (today - day).days > retention_days():
        return {}
    store.ensure_schema()
    with store.transaction() as cursor:
        rows = cursor.execute("""
            SELECT metric, payload, captured_at FROM pms_daily_metrics
            WHERE property_scope = %s AND report_date = %s AND metric = ANY(%s)
        """, (property_scope(prop), day, list(HISTORICAL_FIELDS))).fetchall()
    return {tool: history_result((payload, captured_at), day, tool)
            for tool, payload, captured_at in rows}


def history_result(row, day, tool):
    payload, captured_at = row
    payload = dict(payload)
    movement = MOVEMENTS.get(tool)
    status = {"available": True, "complete": payload.pop("complete"), "fresh": False,
              "source": "daily_history", "reconciled_at": captured_at.isoformat()}
    if "scope" in payload:
        status["scope"] = payload.pop("scope")
    if movement:
        if movement not in payload.get("movements", {}):
            return None
        count = payload["movements"][movement]
        payload = {"count": count, "by_date": {day.isoformat(): count} if count else {}}
    return {**payload, "data": status}


def purge_history(store, limit=100):
    cutoff = now().date() - timedelta(days=retention_days())
    store.ensure_schema()
    with store.transaction() as cursor:
        cursor.execute("""
            WITH expired AS (
                SELECT property_scope, report_date, metric FROM pms_daily_metrics
                WHERE report_date < %s ORDER BY report_date
                LIMIT %s FOR UPDATE SKIP LOCKED
            )
            DELETE FROM pms_daily_metrics m USING expired e
            WHERE (m.property_scope, m.report_date, m.metric) = (e.property_scope, e.report_date, e.metric)
        """, (cutoff, limit))
        return cursor.rowcount
