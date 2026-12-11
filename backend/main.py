"""Configure the FastAPI application and register its routes."""
import asyncio
from contextlib import asynccontextmanager
import logging
import os
from time import perf_counter

import psycopg
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from api_dependencies import auth_router, require_user, verify_production_database_roles
from chat_history import clean_chat_history, retention_period
from routes.chat import ChatRequest, chat, rag_chat, router as chat_router
from routes.health import router as health_router
from pms_config import PMSError
from operational_settings import operational_settings
from pms_worker import lifespan as pms_lifespan
from postgres_store import StorageError
from routes.pms import router as pms_router
from routes.pms_live import router as pms_live_router
from routes.integrations import router as integrations_router
from security import PRODUCTION, RequestLimitsMiddleware, frontend_origins

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app):
    operational_settings()
    retention = retention_period()
    await asyncio.to_thread(verify_production_database_roles)
    async with pms_lifespan(app):
        cleanup = asyncio.create_task(clean_chat_history(retention))
        try:
            yield
        finally:
            cleanup.cancel()
            await asyncio.gather(cleanup, return_exceptions=True)


app = FastAPI(title="Virgo Hotel API", version="0.1.0", lifespan=lifespan, debug=False,
              docs_url=None if PRODUCTION else "/docs", redoc_url=None if PRODUCTION else "/redoc",
              openapi_url=None if PRODUCTION else "/openapi.json")
allowed_hosts = [host.strip() for host in os.getenv("API_ALLOWED_HOSTS", "").split(",") if host.strip()]
if PRODUCTION and (not allowed_hosts or any("*" in host for host in allowed_hosts)):
    raise ValueError("Set API_ALLOWED_HOSTS to the exact API hostnames in production.")
if not PRODUCTION:
    allowed_hosts.extend(("localhost", "127.0.0.1", "testserver"))
app.add_middleware(RequestLimitsMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=frontend_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
    expose_headers=["Retry-After"],
)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts, www_redirect=False)


def set_security_headers(response):
    response.headers.update({
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    })
    if PRODUCTION:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    if response.headers.get("content-type", "").startswith("application/json"):
        response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
    return response


@app.middleware("http")
async def prevent_pms_response_storage(request, call_next):
    started = perf_counter()
    response = await call_next(request)
    path = request.url.path
    if path.startswith(("/auth/", "/hotels", "/pms/", "/integrations/", "/webhooks/")):
        response.headers["Cache-Control"] = "no-store"
    if path.startswith("/hotels/") and path.rstrip("/").endswith(("/dashboard", "/chat", "/chat/rag")):
        elapsed_ms = (perf_counter() - started) * 1000
        response.headers.append("Server-Timing", f"app;dur={elapsed_ms:.1f}")
    return set_security_headers(response)


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    # Never echo submitted passwords or request bodies in validation responses.
    return JSONResponse(status_code=422, content={"detail": [
        {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
        for error in exc.errors()
    ]})

@app.exception_handler(PMSError)
@app.exception_handler(StorageError)
async def pms_error(request, exc):
    return JSONResponse(status_code=503, content={"detail": (
        str(exc) if isinstance(exc, PMSError) else "pms_cache_unavailable"
    )})


@app.exception_handler(psycopg.Error)
async def database_error(request, exc):
    logger.error("Database request failed (%s, SQLSTATE %s)", type(exc).__name__, exc.sqlstate)
    return JSONResponse(status_code=503, content={"detail": "Database temporarily unavailable."})


app.include_router(auth_router)
app.include_router(health_router)
app.include_router(pms_router)
app.include_router(pms_live_router)
app.include_router(chat_router)
app.include_router(integrations_router)
