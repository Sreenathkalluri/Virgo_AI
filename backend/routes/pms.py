"""HTTP entry points for the temporary PMS layer."""
import json
import logging
from datetime import date, datetime, timedelta
from time import perf_counter

from postgres_store import StorageError

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from api_dependencies import require_admin, require_user
from operational_settings import operational_settings
from pms_adapters import ADAPTERS, capabilities
from pms_webhook import InvalidWebhook
from pms_cache import cache
from pms_config import PMSError, authorized_property, properties
from pms_event_bus import publish
from pms_event_inbox import health as event_health
from pms_queries import PMSQueries
from pms_metrics import METRICS

router = APIRouter()
logger = logging.getLogger(__name__)


@router.post("/pms/{property_id}/sync", status_code=202)
def sync(property_id: str, tasks: BackgroundTasks, user=Depends(require_admin)):
    prop = authorized_property(property_id, user)
    service = cache()
    service.store.ping()
    tasks.add_task(service.sync, prop, force=True)
    return {"accepted": True, "property_id": prop.id}


@router.get("/pms/{property_id}/sync-status")
@router.get("/pms/{property_id}/cache-status")
def status(property_id: str, user=Depends(require_user)):
    prop = authorized_property(property_id, user)
    service = cache()
    return {"property_id": prop.id, "provider": prop.provider, "entities": service.status(prop),
            "events": event_health(service, prop)}


def public_integration(prop):
    spec = capabilities(prop.provider)
    return {
        "display_name": spec.display_name,
        "resources": spec.resources,
        "metrics": {
            name: {"label": metric.label, "basis": metric.basis,
                   "supported": metric.supported and set(metric.resources) <= set(spec.resources),
                   "requirements": metric.available_when}
            for name, metric in METRICS.items()
        },
        "capabilities": {
            "streaming": bool(spec.stream_env),
            "webhooks": spec.webhooks,
            "availability_sync": spec.provider_availability and not prop.room_ids,
            "booked_night_lookup": spec.booked_night_lookup,
            "provider_daily_report": spec.daily_provider_report,
            "operational_occupancy": spec.operational_occupancy,
        },
    }


@router.get("/hotels")
def hotels(user=Depends(require_user)):
    return [{"id": prop.id, "name": capabilities(prop.provider).display_name,
             "property_name": prop.name, "provider": prop.provider, "integration": public_integration(prop),
             "latest_date": datetime.now(prop.timezone).date().isoformat()}
            for prop in properties().values() if user["email"].lower() in prop.emails]


class DashboardRequest(BaseModel):
    hotel_id: str = Field(min_length=1, max_length=160)
    snapshot_date: date


class AvailabilitySyncRequest(BaseModel):
    snapshot_date: date


@router.post("/hotels/{hotel_id}/dashboard/availability-sync", status_code=202)
def sync_availability(hotel_id: str, request: AvailabilitySyncRequest, tasks: BackgroundTasks,
                      user=Depends(require_user)):
    prop = authorized_property(hotel_id, user)
    if not capabilities(prop.provider).provider_availability or prop.room_ids:
        raise HTTPException(404, "Availability sync is unavailable for this property.")
    if request.snapshot_date == date.max:
        raise HTTPException(422, "Invalid reporting date.")
    service = cache()
    status = service.sync_night_availability(prop, request.snapshot_date)
    if status == "queued" and not service.background_reads:
        tasks.add_task(service.warm_availability, prop)
    return {"status": status}


@router.get("/hotels/{hotel_id}/booked-night")
def booked_night(hotel_id: str, user=Depends(require_user)):
    prop = authorized_property(hotel_id, user)
    if not capabilities(prop.provider).booked_night_lookup:
        raise HTTPException(404, "Booked-night lookup is unavailable for this property.")
    today = datetime.now(prop.timezone).date()
    query = PMSQueries(cache(), prop, allow_stale=True, cached_only=True)
    return {"date": query.find_booked_night(today)}


@router.get("/hotels/{hotel_id}/occupancy-pacing")
def occupancy_pacing(hotel_id: str, start: date, user=Depends(require_user)):
    prop = authorized_property(hotel_id, user)
    if start > date.max - timedelta(days=14) or start < date.min + timedelta(days=364):
        raise HTTPException(422, "Invalid pacing date.")
    query = PMSQueries(cache(), prop, allow_stale=True, cached_only=True, dashboard=True)
    end = start + timedelta(days=14)
    occupancy = query.execute("get_occupancy", {"start": start.isoformat(), "end": end.isoformat()})
    values = occupancy.get("by_night", {})
    points = []
    for offset in range(14):
        day = start + timedelta(days=offset)
        prior = query.history("get_occupancy", day - timedelta(days=364)) if values else None
        comparable = (prior and prior.get("data", {}).get("complete") and
                      prior.get("basis") == occupancy.get("basis") and
                      prior.get("scope_label") == occupancy.get("scope_label"))
        points.append({
            "date": day,
            "occupancy": values.get(day.isoformat()),
            "comparison": prior.get("booked_occupancy_percent") if comparable else None,
        })
    return {"points": points, "fresh": occupancy.get("data", {}).get("fresh", False)}


@router.post("/hotels/dashboard")
def dashboard_from_body(body: DashboardRequest, user=Depends(require_user)):
    return dashboard(body.hotel_id, body.snapshot_date, user)


@router.get("/hotels/{hotel_id}/dashboard")
@router.post("/hotels/{hotel_id}/dashboard", include_in_schema=False)
def dashboard(hotel_id: str, snapshot_date: date, user=Depends(require_user)):
    prop = authorized_property(hotel_id, user)
    spec = capabilities(prop.provider)
    query = PMSQueries(cache(), prop, allow_stale=True, dashboard=True)
    if snapshot_date == date.max:
        raise HTTPException(422, "Invalid reporting date.")
    today = datetime.now(prop.timezone).date()
    is_future = snapshot_date > today
    args = {"start": snapshot_date.isoformat(), "end": (snapshot_date + timedelta(days=1)).isoformat()}
    retrieval_ms = {}

    def retrieve(label, tool):
        started = perf_counter()
        result = query.execute(tool, args)
        retrieval_ms[label] = round((perf_counter() - started) * 1000, 2)
        return result

    reservations = retrieve("reservations", "get_reservations")
    bookings = retrieve("bookings", "get_booking_activity")
    reservation_status = reservations.get("data")
    if reservation_status is None:
        reservation_status = {key: reservations[key] for key in ("available", "complete", "error")
                              if key in reservations}
    financial = {}
    for label, entity, tool in (("revenue", "financial_transactions", "calculate_revenue"),
                                ("payments", "payments", "get_payment_summary")):
        if is_future or entity not in spec.resources:
            continue
        started = perf_counter()
        try:
            meta = query.cache.metadata(prop, entity)
            if spec.queued_snapshots and not meta.get("available") and not meta.get("writing"):
                query.cache.request_mews_refresh(prop, entity)
        except (PMSError, StorageError):
            meta = {"available": False, "fresh": False, "error": "pms_cache_unavailable"}
        financial[label] = (query.execute(tool, args) if meta.get("available")
                            else query.history(tool, snapshot_date) or {"data": meta})
        retrieval_ms[label] = round((perf_counter() - started) * 1000, 2)
    occupancy = retrieve("occupancy", "get_occupancy")
    movements = reservations.get("movements", {})
    operational = ({"operationalOccupancy": retrieve("operationalOccupancy", "get_operational_occupancy")}
                   if spec.operational_occupancy and snapshot_date == today else {})
    cloudbeds_report = {}
    if spec.daily_provider_report and snapshot_date == today:
        report = query.execute("get_cloudbeds_dashboard", args)
        cloudbeds_report["cloudbedsDashboard"] = report if "status" in report else {"status": report}
    inventory = query.execute("get_room_inventory", {}) if snapshot_date == today else None
    availability_sync = {}
    if spec.provider_availability and not prop.room_ids:
        try:
            availability_sync["availabilitySync"] = query.cache.night_availability_sync_status(prop, snapshot_date)
        except (PMSError, StorageError):
            availability_sync["availabilitySync"] = "unavailable"
    return {**operational, **cloudbeds_report, **availability_sync, "liveUpdates": True, "retrievalMs": retrieval_ms,
            "integration": public_integration(prop),
            "date": snapshot_date, "reportingToday": today, "reportingTimeZone": str(prop.timezone),
            "bookingActivity": {"count": bookings.get("count"), "status": bookings.get("data", bookings)},
            "roomInventory": inventory,
            "isFuture": is_future, "occupancyBasis": occupancy.get("basis"), "occupancyScope": occupancy.get("scope_label"), "kpis": {
        "occupancyToday": occupancy.get("booked_occupancy_percent"),
        "roomsOccupied": occupancy.get("booked_room_nights"),
        "roomsAvailable": occupancy.get("unbooked_room_nights"),
        "usableRoomNights": occupancy.get("usable_room_nights"),
        "physicalRooms": occupancy.get("rooms") or (len(prop.room_ids) if prop.room_ids else None),
    }, "reservationActivity": {
        "status": reservation_status, "total": reservations.get("count"), "byStatus": reservations.get("by_status", {}),
        "averageStayNights": reservations.get("average_scheduled_stay_nights"),
    }, "financial": {label: {"totals": result.get("totals"), "basis": result.get("basis"),
                              "roomRevenue": result.get("room_revenue"),
                              "count": result.get("count"), "status": result.get("data", result)}
                    for label, result in financial.items()},
    "arrivalsToday": movements.get("arrivals"), "departuresToday": movements.get("departures"),
        "dataStatus": {"occupancy": occupancy.get("data", occupancy),
                       "arrivals": reservation_status, "departures": reservation_status}}


def provider_event(provider, event, supplied_secret):
    adapter = ADAPTERS[provider]
    try:
        source_id = adapter.webhook_source(event)
    except InvalidWebhook as exc:
        raise HTTPException(400, str(exc)) from None
    prop = next((p for p in properties().values() if p.provider == provider and p.source_id == source_id), None)
    if prop is None or not adapter.verify_webhook(prop, supplied_secret):
        raise HTTPException(403, "Invalid webhook credentials.")
    try:
        changes = adapter.webhook_changes(event)
        ignored = adapter.webhook_observations(event, changes)
    except InvalidWebhook as exc:
        raise HTTPException(400, str(exc)) from None
    if changes or ignored:
        publish(cache(), prop, changes, ignored)
    else:
        logger.info("PMS webhook had no supported changes", extra={
            "provider": prop.provider, "property_id": prop.id, "processing_status": "ignored",
        })


async def receive_webhook(request, provider):
    secret = request.headers.get(operational_settings().PMS_WEBHOOK_HEADER, "")
    if not secret:
        raise HTTPException(403, "Invalid webhook credentials.")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > operational_settings().API_BODY_LIMIT_BYTES:
            raise HTTPException(413, "Webhook body too large.")
    try:
        event = json.loads(body)
    except (ValueError, UnicodeError):
        raise HTTPException(400, "Invalid webhook body.") from None
    await run_in_threadpool(provider_event, provider, event, secret)
    return Response(status_code=204)


@router.post("/webhooks/{provider}", status_code=204)
async def provider_webhook(request: Request, provider: str):
    adapter = ADAPTERS.get(provider)
    if adapter is None or not adapter.capabilities.webhooks:
        raise HTTPException(404, "PMS webhook provider not found.")
    return await receive_webhook(request, provider)
