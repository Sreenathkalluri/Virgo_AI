"""Send property-scoped dashboard invalidations from the shared PMS cache."""
import asyncio
from datetime import date
from time import monotonic

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
import psycopg
from starlette.concurrency import run_in_threadpool

from accounts.api_dependencies import require_user
from pms.snapshots.pms_cache import cache
from pms.pms_config import PMSError, authorized_property
from storage.postgres_store import StorageError
from accounts.security import allowed_browser_origins, dashboard_connection, rate_limits

router = APIRouter()
CHECK_INTERVAL = 2
SESSION_INTERVAL = 30


@router.websocket("/hotels/{hotel_id}/dashboard/live")
async def dashboard_live(socket: WebSocket, hotel_id: str, snapshot_date: date):
    if socket.headers.get("origin") not in allowed_browser_origins(socket) or snapshot_date == date.max:
        await socket.close(code=1008)
        return

    def authorize():
        user = require_user(socket)
        return authorized_property(hotel_id, user), user["email"].casefold()

    try:
        rate_limits.check("websocket-ip", socket.client.host if socket.client else "", 120)
        prop, account = await run_in_threadpool(authorize)
        with dashboard_connection(account):
            await socket.accept()
            revision = None
            checked = monotonic()
            while True:
                heartbeat = monotonic() - checked >= SESSION_INTERVAL
                if heartbeat:
                    prop, _ = await run_in_threadpool(authorize)
                    checked = monotonic()
                current = await run_in_threadpool(lambda: cache().dashboard_revision(prop, snapshot_date))
                if heartbeat or current != revision:
                    await socket.send_json({"revision": current})
                    revision = current
                try:
                    message = await asyncio.wait_for(socket.receive(), timeout=CHECK_INTERVAL)
                except TimeoutError:
                    continue
                if message["type"] == "websocket.receive":
                    await socket.close(code=1008)
                return
    except WebSocketDisconnect:
        return
    except HTTPException as exc:
        await socket.close(code=1008 if exc.status_code < 500 else 1013)
    except (PMSError, StorageError, psycopg.Error):
        await socket.close(code=1013)
