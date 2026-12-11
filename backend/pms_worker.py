"""Background reconciliation and Mews WebSocket consumption."""
import asyncio
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from postgres_errors import LeaseBusy, StorageError
from websockets.exceptions import WebSocketException

from api_dependencies import verify_production_database_roles
from operational_settings import operational_settings
from pms_adapters import adapter_type, capabilities
from pms_cache import cache
from pms_config import PMSError, properties
from pms_daily_history import HISTORICAL_FIELDS, purge_history, save_history
from pms_event_bus import receive
from pms_event_inbox import purge as purge_events
from pms_queries import PMSQueries
from runtime_config import load_environment

logger = logging.getLogger(__name__)
socket_logger = logging.getLogger("pms.websocket.protocol")
socket_logger.addHandler(logging.NullHandler())
socket_logger.propagate = False
RECONCILE_RETRY_DELAYS = (15, 30, 60)


def log_worker_failure(message, exc):
    reason = str(exc) if isinstance(exc, PMSError) else ""
    if re.fullmatch(r"[a-z][a-z0-9_]{0,79}", reason):
        logger.warning("%s (%s)", message, reason)
    else:
        sqlstate = getattr(exc.__cause__, "sqlstate", None)
        logger.warning("%s (%s%s)", message, type(exc).__name__, f", SQLSTATE {sqlstate}" if sqlstate else "")


async def reconcile(prop, entities, *, initial_delay=0):
    spec = capabilities(prop.provider)
    interval = prop.reconcile_seconds or max(spec.reconcile_minimum,
                                            int(os.getenv(spec.reconcile_env, str(spec.reconcile_default))))
    if initial_delay:
        await asyncio.sleep(initial_delay)
    while True:
        pending = entities
        for delay in (*RECONCILE_RETRY_DELAYS, None):
            service = None
            try:
                service = cache()
                pending = await asyncio.to_thread(service.sync, prop, entities=pending)
            except LeaseBusy:
                pass
            except (PMSError, StorageError) as exc:
                log_worker_failure("PMS reconciliation unavailable", exc)
            if not pending or delay is None:
                break
            if service is not None:
                delay = max(delay, adapter_type(prop.provider).retry_after(service.http))
            await asyncio.sleep(delay)
        await asyncio.sleep(interval)


async def listen_provider(prop):
    delay = 1
    while True:
        try:
            service = cache()
            if not await asyncio.to_thread(service.store.event_schema_ready):
                await asyncio.sleep(30)
                continue
            adapter = service.adapter(prop)
            async for changes in adapter.stream_packets():
                delay = 1
                if changes:
                    await asyncio.to_thread(service.enqueue_events, prop, changes)
        except (PMSError, StorageError, WebSocketException, OSError, ValueError, TimeoutError, AttributeError, TypeError) as exc:
            log_worker_failure("Mews event connection interrupted", exc)
        await asyncio.sleep(delay)
        delay = min(delay * 2, 60)


async def consume_events(prop, capacity):
    while True:
        try:
            async with capacity:
                await asyncio.to_thread(cache().drain_events, prop)
        except (PMSError, StorageError):
            await asyncio.sleep(5)
        else:
            await asyncio.sleep(operational_settings().PMS_EVENT_POLL_SECONDS)


async def refresh_requested_mews_snapshots(prop):
    while True:
        try:
            await asyncio.to_thread(cache().drain_mews_refreshes, prop)
        except LeaseBusy:
            pass
        except (PMSError, StorageError) as exc:
            log_worker_failure("Requested Mews snapshot refresh unavailable", exc)
        await asyncio.sleep(operational_settings().PMS_SNAPSHOT_POLL_SECONDS)


async def consume_service_bus(configured):
    while True:
        await asyncio.to_thread(receive, cache(), configured)
        await asyncio.sleep(1)


async def warm_mews_availability(prop):
    while True:
        try:
            await asyncio.to_thread(cache().warm_availability, prop)
        except LeaseBusy:
            pass
        except (PMSError, StorageError) as exc:
            log_worker_failure("Mews availability cache unavailable", exc)
        await asyncio.sleep(operational_settings().PMS_AVAILABILITY_POLL_SECONDS)


async def backfill_mews_availability(prop):
    while True:
        try:
            await asyncio.to_thread(cache().backfill_mews_availability, prop)
        except LeaseBusy:
            pass
        except (PMSError, StorageError) as exc:
            log_worker_failure("Mews availability date backfill is temporarily unavailable", exc)
        await asyncio.sleep(operational_settings().PMS_AVAILABILITY_BACKFILL_SECONDS)


async def refresh_cloudbeds_occupancy(prop):
    interval = max(30, int(os.getenv("PMS_RECONCILE_SECONDS", "300")))
    while True:
        try:
            await asyncio.to_thread(cache().refresh_operational_occupancy, prop)
        except LeaseBusy:
            pass
        except (PMSError, StorageError) as exc:
            log_worker_failure("Cloudbeds operational occupancy refresh unavailable", exc)
        await asyncio.sleep(interval)


async def warm_cloudbeds_dashboard(prop):
    while True:
        try:
            await asyncio.to_thread(cache().warm_cloudbeds_dashboard, prop)
        except LeaseBusy:
            pass
        except (PMSError, StorageError) as exc:
            log_worker_failure("Cloudbeds dashboard cache unavailable", exc)
        await asyncio.sleep(operational_settings().PMS_DASHBOARD_WARM_SECONDS)


def warm_daily_reservations(prop):
    day = datetime.now(prop.timezone).date()
    service = cache()
    if service.metadata(prop, "reservations")["available"]:
        PMSQueries(service, prop, allow_stale=True, dashboard=True, warm_daily=True).execute(
            "get_reservations", {"start": day.isoformat(), "end": (day + timedelta(days=1)).isoformat()},
        )


async def refresh_daily_reservations(prop):
    while True:
        try:
            await asyncio.to_thread(warm_daily_reservations, prop)
        except LeaseBusy:
            pass
        except (PMSError, StorageError) as exc:
            log_worker_failure("Daily reservation summary refresh unavailable", exc)
        await asyncio.sleep(operational_settings().PMS_DASHBOARD_WARM_SECONDS)


def capture_daily_metrics(prop):
    started = datetime.now(prop.timezone)
    service = cache()
    query = PMSQueries(service, prop, dashboard=True, warm_daily=True, use_history=False)
    for day in (started.date(), started.date() - timedelta(days=1)):
        args = {"start": day.isoformat(), "end": (day + timedelta(days=1)).isoformat()}
        tools = dict.fromkeys(HISTORICAL_FIELDS)
        if day == started.date():
            tools["get_room_inventory"] = None
            spec = capabilities(prop.provider)
            if spec.operational_occupancy:
                tools["get_operational_occupancy"] = None
            if spec.daily_provider_report:
                tools["get_cloudbeds_dashboard"] = None
        results = {name: query.execute(name, {} if name == "get_room_inventory" else args) for name in tools}
        save_history(service.store, prop, day, started, results)


async def persist_daily_metrics(prop):
    interval = max(60, int(os.getenv("PMS_RECONCILE_SECONDS", "300")))
    while True:
        try:
            await asyncio.to_thread(capture_daily_metrics, prop)
        except LeaseBusy:
            pass
        except (PMSError, StorageError) as exc:
            log_worker_failure("PMS daily metrics capture unavailable", exc)
        await asyncio.sleep(interval)


async def clean_expired_cache():
    while True:
        try:
            store = cache().store
            removed = await asyncio.to_thread(store.purge_expired)
            removed += await asyncio.to_thread(purge_history, store)
            event_batch = operational_settings().PMS_EVENT_CLEANUP_BATCH
            removed_events = await asyncio.to_thread(purge_events, store, event_batch)
        except (PMSError, StorageError) as exc:
            log_worker_failure("PostgreSQL cache cleanup unavailable", exc)
            await asyncio.sleep(60)
        else:
            await asyncio.sleep(1 if removed >= 100 or removed_events >= event_batch else 60)


def start_tasks(configured):
    tasks = []
    if os.getenv("PMS_BACKGROUND_WORKER", "0") == "1":
        tasks.append(asyncio.create_task(clean_expired_cache()))
        if os.getenv("PMS_SERVICE_BUS_NAMESPACE"):
            tasks.append(asyncio.create_task(consume_service_bus(configured)))
        event_capacity = asyncio.Semaphore(operational_settings().PMS_EVENT_WORKER_CONCURRENCY)
        for prop in configured.values():
            spec = capabilities(prop.provider)
            groups = spec.reconcile_groups or ((0, spec.resources),)
            for delay, resources in groups:
                tasks.append(asyncio.create_task(reconcile(prop, resources, initial_delay=delay)))
            if "reservations" in spec.resources:
                tasks.append(asyncio.create_task(refresh_daily_reservations(prop)))
            tasks.append(asyncio.create_task(persist_daily_metrics(prop)))
            if spec.queued_snapshots:
                tasks.append(asyncio.create_task(refresh_requested_mews_snapshots(prop)))
            tasks.append(asyncio.create_task(consume_events(prop, event_capacity)))
            if spec.operational_occupancy:
                tasks.append(asyncio.create_task(refresh_cloudbeds_occupancy(prop)))
            if spec.daily_provider_report:
                tasks.append(asyncio.create_task(warm_cloudbeds_dashboard(prop)))
            if spec.provider_availability and not prop.room_ids:
                tasks.append(asyncio.create_task(warm_mews_availability(prop)))
                tasks.append(asyncio.create_task(backfill_mews_availability(prop)))
            if spec.stream_env and os.getenv(spec.stream_env, "1") == "1":
                tasks.append(asyncio.create_task(listen_provider(prop)))
    return tasks


@asynccontextmanager
async def lifespan(app):
    configured = properties()
    if configured:
        try:
            await asyncio.to_thread(cache().store.initialize_event_schema)
        except (PMSError, StorageError) as exc:
            log_worker_failure("PMS schema initialization failed; check PMS_MIGRATION_DATABASE_URL", exc)
    tasks = start_tasks(configured)
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_worker():
    operational_settings()
    await asyncio.to_thread(verify_production_database_roles)
    configured = properties()
    if configured:
        await asyncio.to_thread(cache().store.initialize_event_schema)
    tasks = start_tasks(configured)
    if not tasks:
        raise PMSError("no_pms_worker_tasks_configured")
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    load_environment()
    os.environ.setdefault("PMS_BACKGROUND_WORKER", "1")
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_worker())
