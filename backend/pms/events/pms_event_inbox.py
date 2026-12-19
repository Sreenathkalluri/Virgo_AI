"""Durable PostgreSQL inbox for provider-triggered cache refreshes."""
import logging
from random import uniform
from uuid import uuid4
from collections.abc import Sequence

from psycopg.types.json import Jsonb

from pms.providers.pms_adapters import capabilities
from pms.pms_config import PMSError, Property
from config.operational_settings import operational_settings
from pms.events.pms_webhook import IgnoredWebhook, WebhookChange

logger = logging.getLogger(__name__)
AUTH_ERRORS = frozenset({
    "provider_http_401", "provider_http_403", "missing_or_invalid_credentials", "mews_enterprise_token_required",
})


def paused(service, prop, *, reason=None):
    if not service.store.event_schema_ready():
        return False
    with service.store.transaction() as cursor:
        return cursor.execute("""
            SELECT 1 FROM pms_integration_pauses WHERE scope = %s AND retry_at > now()
                AND (%s::text IS NULL OR reason = %s)
        """, (service.key(prop, "reservations"), reason, reason)).fetchone() is not None


def pause(service, prop, reason, seconds):
    with service.store.transaction() as cursor:
        cursor.execute("""
            INSERT INTO pms_integration_pauses (scope, retry_at, reason)
            VALUES (%s, now() + make_interval(secs => %s), %s)
            ON CONFLICT (scope) DO UPDATE SET
                retry_at = GREATEST(pms_integration_pauses.retry_at, EXCLUDED.retry_at),
                reason = EXCLUDED.reason
        """, (service.key(prop, "reservations"), seconds, reason))



def observations_ready(cursor):
    return cursor.execute("""
        SELECT COALESCE(
            has_table_privilege(to_regclass('pms_ignored_events'), 'INSERT')
            AND has_table_privilege(to_regclass('pms_ignored_events'), 'SELECT')
            AND has_table_privilege(to_regclass('pms_ignored_events'), 'DELETE'), false)
    """).fetchone()[0]


def enqueue(service, prop: Property, changes: Sequence[WebhookChange], ignored: Sequence[IgnoredWebhook] = ()):
    debounce = operational_settings().PMS_EVENT_DEBOUNCE_SECONDS
    if not service.store.event_schema_ready():
        raise PMSError("pms_event_schema_unavailable")
    if any(change.entity not in capabilities(prop.provider).resources for change in changes):
        raise PMSError("unsupported_entity")
    identity = Jsonb({"property_id": prop.id, "integration_id": prop.id,
                      "provider": prop.provider, "external_property_id": prop.source_id})
    records = [(service.key(prop, change.entity), change.delivery_id or uuid4().hex, change)
               for change in changes]
    with service.store.transaction() as cursor:
        journal_ready = observations_ready(cursor)
        if ignored and not journal_ready:
            raise PMSError("pms_event_observations_unavailable")
        if records and journal_ready:
            cursor.executemany("""
                INSERT INTO pms_events
                    (scope, delivery_id, record_id, deletion_hint, available_at,
                     integration, event_type, provider_timestamp)
                VALUES (%s, %s, %s, %s, now() + make_interval(secs => %s), %s, %s, %s)
                ON CONFLICT (scope, delivery_id) DO NOTHING
            """, [(scope, delivery, change.record_id, change.deletion_hint, debounce,
                   identity, change.event_type, change.occurred_at) for scope, delivery, change in records])
        elif records:
            cursor.executemany("""
                INSERT INTO pms_events (scope, delivery_id, record_id, deletion_hint, available_at)
                VALUES (%s, %s, %s, %s, now() + make_interval(secs => %s))
                ON CONFLICT (scope, delivery_id) DO NOTHING
            """, [(scope, delivery, change.record_id, change.deletion_hint, debounce)
                  for scope, delivery, change in records])
        persisted = cursor.rowcount if records else 0
        if ignored:
            cursor.executemany("""
                INSERT INTO pms_ignored_events (id, scope, integration, classification, fingerprint)
                VALUES (%s, %s, %s, %s, %s)
            """, [(uuid4().hex, service.key(prop, "reservations"), identity, item.classification, item.fingerprint)
                  for item in ignored])
    logger.info("PMS refresh batch received", extra={
        "property_id": prop.id, "provider": prop.provider, "processing_status": "queued",
        "received_count": len(changes), "queued_count": persisted,
        "duplicate_count": len(changes) - persisted, "ignored_count": len(ignored),
    })


def claim(store, scope):
    token = uuid4().hex
    settings = operational_settings()
    with store.transaction() as cursor:
        cursor.execute("""
            WITH ready AS (
                SELECT delivery_id FROM pms_events WHERE scope = %s AND (
                    (status IN ('pending', 'retry') AND available_at <= now())
                    OR (status = 'processing' AND lease_until <= now())
                )
                ORDER BY available_at, delivery_id LIMIT %s FOR UPDATE SKIP LOCKED
            )
            UPDATE pms_events AS e
            SET status = 'processing', claim_token = %s, lease_until = now() + make_interval(secs => %s)
            FROM ready WHERE e.scope = %s AND e.delivery_id = ready.delivery_id
            RETURNING e.record_id, e.delivery_id, e.deletion_hint
        """, (scope, settings.PMS_EVENT_CLAIM_BATCH, token, settings.PMS_EVENT_CLAIM_LEASE_SECONDS, scope))
        return token, cursor.fetchall()


def complete(batch, scope, token, deliveries):
    rows = batch.statements.run("""
        UPDATE pms_events SET status = 'completed', finished_at = now(), attempts = attempts + 1,
            claim_token = NULL, lease_until = NULL, last_error = NULL,
            attempt_history = attempt_history || jsonb_build_object('at', now(), 'status', 'completed')
        WHERE scope = %s AND claim_token = %s AND delivery_id = ANY(%s)
    """, (scope, token, deliveries))
    if rows.rowcount != len(deliveries):
        raise PMSError("event_claim_lost")


def owns_claim(store, scope, token, deliveries):
    with store.transaction() as cursor:
        count, = cursor.execute("""
            SELECT count(*) FROM pms_events
            WHERE scope = %s AND claim_token = %s AND delivery_id = ANY(%s)
              AND status = 'processing' AND lease_until > now()
        """, (scope, token, deliveries)).fetchone()
    return count == len(deliveries)


def fail(store, prop, scope, token, deliveries, error, retry_after=0):
    reason = str(error) if isinstance(error, PMSError) else "storage_unavailable"
    permanent = reason in AUTH_ERRORS or reason in {
        "provider_http_400",
        "provider_property_mismatch", "provider_record_mismatch", "invalid_provider_identifier",
    }
    if reason.startswith("provider_http_") and not reason.removeprefix("provider_http_").isdigit():
        reason = "record_refresh_failed"
    elif not permanent and reason not in {
        "provider_rate_limited", "provider_retry_exhausted", "provider_record_version_regressed",
        "storage_unavailable", "event_claim_lost", "record_refresh_failed", "provider_record_not_visible",
    }:
        reason = "record_refresh_failed"
    maximum = operational_settings().PMS_EVENT_MAX_ATTEMPTS
    with store.transaction() as cursor:
        cursor.execute("""
            UPDATE pms_events SET
                status = CASE WHEN %s OR attempts + 1 >= %s THEN 'failed' ELSE 'retry' END,
                finished_at = CASE WHEN %s OR attempts + 1 >= %s THEN now() END,
                available_at = now() + make_interval(secs => GREATEST(
                    %s, LEAST(3600, 15 * power(2, LEAST(attempts, 8))) * %s)),
                attempts = attempts + 1, last_error = %s, claim_token = NULL, lease_until = NULL,
                attempt_history = attempt_history || jsonb_build_object('at', now(), 'error', %s::text)
            WHERE scope = %s AND claim_token = %s AND delivery_id = ANY(%s)
            RETURNING status, delivery_id
        """, (permanent, maximum, permanent, maximum, retry_after, uniform(0.75, 1.25),
              reason, reason, scope, token, deliveries))
        results = cursor.fetchall()
    for status, delivery_id in results:
        logger.warning("PMS event refresh failed", extra={
            "provider": prop.provider, "property_id": prop.id, "event_id": delivery_id,
            "processing_status": status, "error_code": reason,
        })


def defer_claim(store, scope, token, retry_after):
    """Release unattempted rows after a provider rate limit."""
    with store.transaction() as cursor:
        cursor.execute("""
            UPDATE pms_events SET status = 'retry', claim_token = NULL, lease_until = NULL,
                available_at = now() + make_interval(secs => %s)
            WHERE scope = %s AND claim_token = %s
        """, (retry_after, scope, token))


def health(service, prop):
    scopes = {service.key(prop, entity): entity for entity in capabilities(prop.provider).resources}
    if not service.store.event_schema_ready():
        return {"queue": {}, "checkpoints": {}, "pause": None, "schema_ready": False}
    with service.store.transaction() as cursor:
        records = cursor.execute("""
            SELECT scope, status, count(*), min(received_at)
            FROM pms_events WHERE scope = ANY(%s) GROUP BY scope, status
        """, (list(scopes),)).fetchall()
        checkpoints = cursor.execute("""
            SELECT scope, checkpoint, last_full_sync
            FROM pms_sync_checkpoints WHERE scope = ANY(%s)
        """, (list(scopes),)).fetchall()
        ignored = cursor.execute("""
            SELECT classification, count(*) FROM pms_ignored_events WHERE scope = %s
            GROUP BY classification
        """, (service.key(prop, "reservations"),)).fetchall() if observations_ready(cursor) else []
        pause_state = cursor.execute("""
            SELECT reason, retry_at FROM pms_integration_pauses WHERE scope = %s AND retry_at > now()
        """, (service.key(prop, "reservations"),)).fetchone()
    result = {}
    for scope, status, count, oldest in records:
        info = result.setdefault(scopes[scope], {})
        info[status] = {"count": count, "oldest_received_at": oldest}
    return {
        "schema_ready": True,
        "queue": result,
        "ignored": dict(ignored),
        "checkpoints": {scopes[scope]: {"checkpoint": checkpoint, "last_full_sync": full}
                        for scope, checkpoint, full in checkpoints},
        "pause": {"reason": pause_state[0], "retry_at": pause_state[1]} if pause_state else None,
    }


def purge(store, limit=None):
    if not store.event_schema_ready():
        return 0
    settings = operational_settings()
    limit = settings.PMS_EVENT_CLEANUP_BATCH if limit is None else limit
    with store.transaction() as cursor:
        cursor.execute("""
            WITH expired AS (
                SELECT scope, delivery_id FROM pms_events
                WHERE (status = 'completed' AND finished_at < now() - make_interval(days => %s))
                   OR (status IN ('failed', 'dead_letter') AND finished_at < now() - make_interval(days => %s))
                ORDER BY finished_at LIMIT %s FOR UPDATE SKIP LOCKED
            )
            DELETE FROM pms_events e USING expired
            WHERE (e.scope, e.delivery_id) = (expired.scope, expired.delivery_id)
        """, (settings.PMS_EVENT_RETENTION_DAYS, settings.PMS_EVENT_FAILED_RETENTION_DAYS, limit))
        removed = cursor.rowcount
        if observations_ready(cursor):
            cursor.execute("""
                WITH expired AS (
                    SELECT id FROM pms_ignored_events
                WHERE received_at < now() - make_interval(days => %s)
                    ORDER BY received_at LIMIT %s FOR UPDATE SKIP LOCKED
                )
                DELETE FROM pms_ignored_events e USING expired WHERE e.id = expired.id
            """, (settings.PMS_EVENT_RETENTION_DAYS, limit))
            removed += cursor.rowcount
        return removed
