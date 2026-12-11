"""Persist property-scoped daily aggregates independently of cache retention."""
import hashlib
import os
from datetime import timedelta

from psycopg.types.json import Jsonb

from pms_adapters import adapter_type
from pms_cache_common import encode, now
from pms_config import PMSError

HISTORICAL_FIELDS = {
    "get_reservations": ("count", "by_status", "movements", "average_scheduled_stay_nights"),
    "get_booking_activity": ("count", "by_date", "by_status"),
    "get_occupancy": ("rooms", "booked_room_nights", "unbooked_room_nights", "usable_room_nights", "booked_occupancy_percent",
                      "basis", "scope_label"),
    "calculate_revenue": ("basis", "count", "totals", "by_date", "room_revenue"),
    "get_payment_summary": ("basis", "count", "totals", "by_date"),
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


def collect(result, tool, public_statuses):
    status = result.get("data") or result.get("status") or {}
    if not status.get("fresh") or not status.get("available"):
        return None
    if not status.get("complete") and tool != "get_booking_activity":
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
            payload["scope"] = "reservations_in_cached_stay_coverage"
    return payload or None


def save_history(store, prop, day, observed_at, results):
    public_statuses = adapter_type(prop.provider).public_reservation_statuses
    rows = [(property_scope(prop), day, tool, Jsonb(payload), observed_at)
            for tool, result in results.items() if (payload := collect(result, tool, public_statuses)) is not None]
    if not rows:
        return
    store.ensure_schema()
    with store.transaction() as cursor:
        cursor.executemany("""
            INSERT INTO pms_daily_metrics(property_scope, report_date, metric, payload, captured_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (property_scope, report_date, metric) DO UPDATE
            SET payload = excluded.payload, captured_at = excluded.captured_at
            WHERE pms_daily_metrics.captured_at < excluded.captured_at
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
    payload, captured_at = row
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
