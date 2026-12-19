"""Background reconciliation and Mews WebSocket consumption."""
import argparse
import asyncio
import logging
import os
import re
import signal
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta, timezone
from random import uniform

from storage.postgres_errors import LeaseBusy, StorageError
from websockets.exceptions import WebSocketException

from accounts.api_dependencies import verify_production_database_roles
from config.operational_settings import operational_settings
from config.observability import configure_pms_logging
from pms.providers.pms_adapters import adapter_type, capabilities
from pms.snapshots.pms_cache import cache
import pms.snapshots.pms_cache_common as pms_cache_common
from pms.pms_config import PMSError, properties
from pms.reporting.pms_daily_history import HISTORICAL_FIELDS, purge_history, save_history
from pms.events.pms_event_bus import receive
from pms.events.pms_event_inbox import purge as purge_events
from pms.reporting.pms_queries import PMSQueries
from config.runtime_config import load_environment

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


async def sync_with_retries(prop, entities=None, *, force=False, capacity=None):
    spec = capabilities(prop.provider)
    pending = spec.resources if entities is None else entities
    for delay in (*RECONCILE_RETRY_DELAYS, None):
        service = None
        try:
            service = cache()
            options = {"force": True} if force else {}
            if capacity is None:
                pending = await asyncio.to_thread(service.sync, prop, entities=pending, **options)
            else:
                async with capacity:
                    pending = await asyncio.to_thread(service.sync, prop, entities=pending, **options)
        except LeaseBusy:
            pass
        except (PMSError, StorageError) as exc:
            log_worker_failure("PMS reconciliation unavailable", exc)
        if not pending or delay is None:
            return pending
        if service is not None:
            delay = max(delay, adapter_type(prop.provider).retry_after(service.http, prop))
        await asyncio.sleep(delay)


async def reconcile(prop, entities, capacity=None, *, initial_delay=0):
    spec = capabilities(prop.provider)
    interval = prop.reconcile_seconds or max(spec.reconcile_minimum,
                                            int(os.getenv(spec.reconcile_env, str(spec.reconcile_default))))
    if initial_delay:
        await asyncio.sleep(initial_delay)
    rollover = adapter_type(prop.provider).financial_rollover_resources.intersection(entities)
    while True:
        if capacity is None:
            await sync_with_retries(prop, entities)
        else:
            await asyncio.gather(*(sync_with_retries(prop, (entity,), capacity=capacity) for entity in entities))
        delay = interval
        if rollover:
            now = pms_cache_common.now()
            local_day = now.astimezone(prop.timezone).date()
            midnight = datetime.combine(local_day + timedelta(days=1), time.min, prop.timezone)
            delay = min(interval, (midnight.astimezone(timezone.utc) - now).total_seconds())
        await asyncio.sleep(delay)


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
        await asyncio.sleep(delay + uniform(0, min(delay, 5)))
        delay = min(delay * 2, 60)


async def consume_events(prop, capacity):
    while True:
        try:
            async with capacity:
                await asyncio.to_thread(cache().drain_events, prop)
        except (PMSError, StorageError) as exc:
            log_worker_failure(f"PMS event processing unavailable for {prop.provider}/{prop.id}", exc)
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
            log_worker_failure("Requested PMS snapshot refresh unavailable", exc)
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
    query = PMSQueries(service, prop, allow_stale=True, dashboard=True, warm_daily=True, cached_only=True)
    window = {"start": day.isoformat(), "end": (day + timedelta(days=1)).isoformat()}
    source = adapter_type(prop.provider)
    if source.reservation_activity_supported:
        query.execute("get_booking_activity", window)
    if service.metadata(prop, "reservations")["available"]:
        query.execute("get_reservations", window)
        if capabilities(prop.provider).queued_snapshots and not source.reservation_activity_supported:
            query.execute("get_booking_activity", window)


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
        save_history(service.store, prop, day, started, results, archive_stale=day < started.date())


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


async def supervise(operation, *args, **kwargs):
    """Restart a failed loop independently of the other property workers."""
    delay = 1
    while True:
        started = asyncio.get_running_loop().time()
        try:
            await operation(*args, **kwargs)
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            prop = args[0] if args and hasattr(args[0], "provider") else None
            scope = f"{prop.provider}/{prop.id}" if prop else "shared"
            logger.error("Worker loop failed operation=%s scope=%s error=%s",
                         operation.__name__, scope, type(exc).__name__)
            if asyncio.get_running_loop().time() - started >= 60:
                delay = 1
            await asyncio.sleep(delay + uniform(0, min(delay, 5)))
            delay = min(delay * 2, 60)


def start_tasks(configured):
    tasks = []
    if os.getenv("PMS_BACKGROUND_WORKER", "0") == "1":
        tasks.append(asyncio.create_task(supervise(clean_expired_cache)))
        if os.getenv("PMS_SERVICE_BUS_NAMESPACE"):
            tasks.append(asyncio.create_task(supervise(consume_service_bus, configured)))
        policy = operational_settings()
        event_capacity = asyncio.Semaphore(policy.PMS_EVENT_WORKER_CONCURRENCY)
        reconcile_capacity = asyncio.Semaphore(policy.PMS_RECONCILE_CONCURRENCY)
        for prop in configured.values():
            spec = capabilities(prop.provider)
            groups = spec.reconcile_groups or ((0, spec.resources),)
            for delay, resources in groups:
                tasks.append(asyncio.create_task(supervise(reconcile, prop, resources, reconcile_capacity, initial_delay=delay)))
            if "reservations" in spec.resources:
                tasks.append(asyncio.create_task(supervise(refresh_daily_reservations, prop)))
            tasks.append(asyncio.create_task(supervise(persist_daily_metrics, prop)))
            tasks.append(asyncio.create_task(supervise(refresh_requested_mews_snapshots, prop)))
            tasks.append(asyncio.create_task(supervise(consume_events, prop, event_capacity)))
            if spec.operational_occupancy:
                tasks.append(asyncio.create_task(supervise(refresh_cloudbeds_occupancy, prop)))
            if spec.daily_provider_report:
                tasks.append(asyncio.create_task(supervise(warm_cloudbeds_dashboard, prop)))
            if spec.provider_availability and not prop.room_ids:
                tasks.append(asyncio.create_task(supervise(warm_mews_availability, prop)))
                tasks.append(asyncio.create_task(supervise(backfill_mews_availability, prop)))
            if spec.stream_env and os.getenv(spec.stream_env, "1") == "1":
                tasks.append(asyncio.create_task(supervise(listen_provider, prop)))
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
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    if os.name != "nt":
        loop.add_signal_handler(signal.SIGTERM, stopped.set)
    stop_task = asyncio.create_task(stopped.wait())
    running = asyncio.gather(*tasks)
    try:
        done, _ = await asyncio.wait((running, stop_task), return_when=asyncio.FIRST_COMPLETED)
        if running in done:
            await running
    finally:
        if os.name != "nt":
            loop.remove_signal_handler(signal.SIGTERM)
        stop_task.cancel()
        running.cancel()
        await asyncio.gather(running, stop_task, *tasks, return_exceptions=True)


def verify_snapshot(service, prop, entity):
    meta, pages = service.scan(prop, entity, cached_only=True, track_access=False)
    today = datetime.now(prop.timezone).date()
    if not meta["complete"] or not service.current_coverage(prop, entity, meta, today):
        raise PMSError("incomplete_snapshot")
    return sum(len(page) for page in pages)


async def sync_once(property_id=None, *, force=False):
    configured = properties()
    if property_id and property_id not in configured:
        raise PMSError("unknown_pms_property")
    selected = (configured[property_id],) if property_id else tuple(configured.values())
    if not selected:
        raise PMSError("no_pms_properties_configured")
    await asyncio.to_thread(verify_production_database_roles)
    service = cache()
    try:
        await asyncio.to_thread(service.store.initialize_event_schema)
    except StorageError as exc:
        log_worker_failure("PMS schema initialization failed; check PMS_MIGRATION_DATABASE_URL", exc)
        return False
    complete = True
    for prop in selected:
        failed = await sync_with_retries(prop, force=force)
        for entity in capabilities(prop.provider).resources:
            try:
                if entity in failed:
                    meta = await asyncio.to_thread(service.metadata, prop, entity)
                    raise PMSError(meta["error"] or "sync_deferred")
                count = await asyncio.to_thread(verify_snapshot, service, prop, entity)
                logger.info("%s/%s/%s: %d records read from PostgreSQL", prop.provider, prop.id, entity, count)
            except (PMSError, StorageError) as exc:
                complete = False
                log_worker_failure(f"{prop.provider}/{prop.id}/{entity} unavailable", exc)
    return complete


def main():
    parser = argparse.ArgumentParser(description="Run PMS reconciliation")
    parser.add_argument("--once", action="store_true", help="Sync and verify all configured resource snapshots")
    parser.add_argument("--property", help="Limit --once to one configured property ID")
    parser.add_argument("--force", action="store_true", help="Rebuild snapshots even if already fresh")
    args = parser.parse_args()
    if (args.property or args.force) and not args.once:
        parser.error("--property and --force require --once")
    load_environment()
    os.environ.setdefault("PMS_BACKGROUND_WORKER", "1")
    logging.basicConfig(level=logging.INFO)
    configure_pms_logging()
    try:
        if args.once:
            raise SystemExit(0 if asyncio.run(sync_once(args.property, force=args.force)) else 1)
        asyncio.run(run_worker())
    except (PMSError, StorageError) as exc:
        log_worker_failure("PMS worker unavailable", exc)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
