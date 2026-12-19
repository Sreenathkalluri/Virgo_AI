"""Request limits and browser trust boundaries for the API."""
from collections import OrderedDict, deque
from contextlib import contextmanager
from math import ceil
import os
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

PRODUCTION = os.getenv("APP_ENV", "development").strip().lower() == "production"
from config.operational_settings import operational_settings

MAX_BODY_BYTES = operational_settings().API_BODY_LIMIT_BYTES


def frontend_origins():
    configured = os.getenv("FRONTEND_ORIGIN", "").strip().rstrip("/")
    origins = []
    if configured:
        origin = urlsplit(configured)
        if (origin.scheme not in ({"https"} if PRODUCTION else {"http", "https"})
                or not origin.hostname or origin.username is not None or origin.path
                or origin.query or origin.fragment):
            raise ValueError("FRONTEND_ORIGIN must be a single trusted web origin.")
        origin.port  # Validate any explicit port.
        origins.append(configured)
    if not PRODUCTION:
        origins.extend(f"http://{host}:{port}" for host in ("localhost", "127.0.0.1") for port in (5713, 5173))
    elif not origins:
        raise ValueError("Set FRONTEND_ORIGIN to the trusted HTTPS frontend in production.")
    return list(dict.fromkeys(origins))


def allowed_browser_origins(connection):
    scheme = "https" if connection.base_url.scheme in {"https", "wss"} else "http"
    return {*frontend_origins(), str(connection.base_url.replace(scheme=scheme)).rstrip("/")}


def check_browser_write(request):
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    origin = request.headers.get("origin")
    fetch_site = request.headers.get("sec-fetch-site")
    if (origin is not None and origin not in allowed_browser_origins(request)) or (
        origin is None and fetch_site not in {None, "same-origin"}
    ):
        raise HTTPException(403, "Request origin is not allowed.")
    if origin is not None or fetch_site is not None:
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise HTTPException(415, "Use application/json for browser writes.")


class RateLimits:
    """Thread-safe, bounded sliding windows for a single API process."""

    def __init__(self):
        self.windows = OrderedDict()
        self.lock = Lock()

    def check(self, group, identity, limit, seconds=60):
        now = monotonic()
        key = (group, identity)
        with self.lock:
            while self.windows and next(iter(self.windows.values()))[-1] <= now - 600:
                self.windows.popitem(last=False)
            window = self.windows.get(key)
            if window is None:
                if len(self.windows) >= 10000:
                    raise self.limited(60)
                window = self.windows[key] = deque()
            while window and window[0] <= now - seconds:
                window.popleft()
            if len(window) >= limit:
                raise self.limited(max(1, ceil(window[0] + seconds - now)))
            window.append(now)
            self.windows.move_to_end(key)

    @staticmethod
    def limited(retry_after):
        return HTTPException(429, "Too many requests. Try again shortly.", headers={"Retry-After": str(retry_after)})


rate_limits = RateLimits()
dashboard_connections = {}
dashboard_connection_lock = Lock()


@contextmanager
def dashboard_connection(account):
    with dashboard_connection_lock:
        open_count = dashboard_connections.get(account, 0)
        if open_count >= 8:
            raise RateLimits.limited(30)
        dashboard_connections[account] = open_count + 1
    try:
        yield
    finally:
        with dashboard_connection_lock:
            count = dashboard_connections[account] - 1
            if count:
                dashboard_connections[account] = count
            else:
                del dashboard_connections[account]


def rate_limit_signed_in(request, user):
    path = request.url.path.rstrip("/")
    if request.scope["type"] == "websocket":
        return
    if path.endswith(("/chat", "/chat/rag")):
        rate_limits.check("chat-account", user["id"], operational_settings().API_CHAT_REQUESTS_PER_MINUTE)
    elif path.endswith(("/sync", "/availability-sync")):
        rate_limits.check("sync-account", user["id"], operational_settings().API_SYNC_REQUESTS_PER_MINUTE)
    elif path.startswith("/integrations/") and path.endswith("/connection"):
        rate_limits.check("integration-account", user["id"], operational_settings().API_INTEGRATION_REQUESTS_PER_MINUTE)
    else:
        rate_limits.check("session-account", user["id"], operational_settings().API_SESSION_REQUESTS_PER_MINUTE)


class RequestLimitsMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] == "OPTIONS":
            await self.app(scope, receive, send)
            return
        limit = None
        path = scope["path"].rstrip("/")
        host = (scope.get("client") or ("unknown",))[0]
        try:
            if path in {"/auth/login", "/auth/signup", "/auth/password"}:
                rate_limits.check("credentials-ip", host, operational_settings().API_CREDENTIAL_REQUESTS_PER_MINUTE)
            elif path.startswith("/webhooks/"):
                rate_limits.check("webhook-ip", host, operational_settings().API_WEBHOOK_REQUESTS_PER_MINUTE)
            elif path not in {"/health", "/ready"}:
                rate_limits.check("api-ip", host, operational_settings().API_PUBLIC_REQUESTS_PER_MINUTE)
            if scope["method"] not in {"GET", "HEAD"}:
                limit = MAX_BODY_BYTES
                length = Headers(scope=scope).get("content-length")
                if length is not None and (not length.isascii() or not length.isdecimal()):
                    raise HTTPException(400, "Invalid Content-Length.")
                if length is not None and (len(length) > len(str(limit)) or int(length) > limit):
                    raise HTTPException(413, "Request body too large.")
        except HTTPException as exc:
            await JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                               headers=exc.headers)(scope, receive, send)
            return
        read_bytes = 0

        async def limited_receive():
            nonlocal read_bytes
            message = await receive()
            read_bytes += len(message.get("body", b""))
            if limit is not None and read_bytes > limit:
                raise HTTPException(413, "Request body too large.")
            return message

        await self.app(scope, limited_receive, send)
