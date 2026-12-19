"""Shared PostgreSQL connection and authentication dependencies."""
import os
from contextlib import contextmanager
from queue import Empty, Full, LifoQueue
from threading import BoundedSemaphore

import psycopg
from fastapi import Depends, HTTPException
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from config.runtime_config import load_environment
from config.operational_settings import operational_settings

load_environment()


def connect(database_url=None):
    # DATABASE_URL takes precedence; otherwise use standard PG* environment variables.
    url = database_url or os.getenv("DATABASE_URL", "")
    if not url and not os.getenv("PGDATABASE"):
        raise HTTPException(503, "Set DATABASE_URL or PGDATABASE in backend/.env.")
    dsn = url.replace("postgresql+psycopg://", "postgresql://", 1)
    options = {"connect_timeout": 5, "row_factory": dict_row}
    if os.getenv("APP_ENV", "development").strip().lower() == "production":
        options["sslmode"] = "verify-full"
        if not conninfo_to_dict(dsn).get("sslrootcert") and not os.getenv("PGSSLROOTCERT"):
            options["sslrootcert"] = "system"
    return psycopg.connect(dsn, **options)


def verify_production_database_roles():
    if os.getenv("APP_ENV", "development").strip().lower() != "production":
        return
    for dsn in dict.fromkeys((None, os.getenv("PMS_DATABASE_URL"))):
        with connect(dsn) as connection:
            role = connection.execute("""
                SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls,
                       has_schema_privilege(current_user, 'public', 'CREATE') AS schema_owner
                FROM pg_roles WHERE rolname = current_user
            """).fetchone()
            if role is None or any(role.values()):
                raise RuntimeError("Production requires a restricted database runtime role.")


# Import after loading .env so cookie settings use the saved configuration.
from accounts.auth import build_auth


def pooled_session_connections(open_connection, *, pool_size=8, pool_timeout=5):
    """Reuse connections while checking session and approval on every request."""
    idle = LifoQueue(maxsize=pool_size)
    capacity = BoundedSemaphore(pool_size)

    @contextmanager
    def checkout():
        if not capacity.acquire(timeout=pool_timeout):
            raise HTTPException(503, "Session service temporarily unavailable.")
        connection = None
        try:
            try:
                connection = idle.get_nowait()
            except Empty:
                connection = open_connection()
            with connection.transaction():
                yield connection
        finally:
            try:
                if connection is not None:
                    if connection.closed or connection.broken:
                        connection.close()
                    else:
                        try:
                            idle.put_nowait(connection)
                        except Full:
                            connection.close()
            finally:
                capacity.release()

    return checkout


policy = operational_settings()
auth_router, require_user = build_auth(connect, session_connect=pooled_session_connections(
    connect, pool_size=policy.AUTH_DB_POOL_SIZE, pool_timeout=policy.AUTH_DB_POOL_TIMEOUT_SECONDS,
))


def require_admin(user=Depends(require_user)):
    admins = {email.strip().casefold() for email in os.getenv("ADMIN_EMAILS", "").split(",") if email.strip()}
    if user["email"].casefold() not in admins:
        raise HTTPException(403, "Administrator access required.")
    return user
