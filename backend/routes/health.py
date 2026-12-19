"""Service liveness and dependency readiness endpoints."""
import logging

import psycopg
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from fastapi import HTTPException

from accounts.api_dependencies import connect
from pms.pms_config import PMSError, properties
from pms.snapshots.pms_cache import cache
from storage.postgres_errors import StorageError

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/health")
def health():
    return {"status": "ok"}


@router.get("/ready")
def ready():
    try:
        with connect() as connection:
            connection.execute("SELECT 1 FROM app_users LIMIT 1")
            connection.execute("SELECT 1 FROM app_sessions LIMIT 1")
        if properties():
            store = cache().store
            if not store.event_schema_ready():
                raise StorageError("PMS event schema unavailable")
            with store.transaction() as cursor:
                cursor.execute("SELECT 1")
    except (psycopg.Error, HTTPException, PMSError, StorageError) as exc:
        logger.warning("Readiness check failed (%s)", type(exc).__name__)
        return JSONResponse({"status": "unavailable"}, status_code=503,
                            headers={"Cache-Control": "no-store"})
    return JSONResponse({"status": "ready"}, headers={"Cache-Control": "no-store"})
