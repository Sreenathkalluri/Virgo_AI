import hashlib
import os
import secrets
import unicodedata
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, EmailStr, Field, SecretStr, field_validator
from pwdlib import PasswordHash
from psycopg.errors import UniqueViolation
from starlette.requests import HTTPConnection

from security import PRODUCTION, check_browser_write, rate_limit_signed_in, rate_limits


password_hasher = PasswordHash.recommended()
dummy_hash = password_hasher.hash(secrets.token_urlsafe(32))

COOKIE_NAME = "hotel_session"
from operational_settings import operational_settings

SESSION_SECONDS = operational_settings().APP_SESSION_SECONDS

# False for local HTTP; enable for HTTPS deployment.
COOKIE_SECURE = PRODUCTION or os.getenv("COOKIE_SECURE", "false").lower() == "true"


class Credentials(BaseModel):
    email: EmailStr
    password: SecretStr = Field(min_length=15, max_length=128)


class ProfileSettings(BaseModel):
    display_name: str = Field(max_length=100)
    default_property_id: str | None = Field(default=None, min_length=1, max_length=160)

    @field_validator("display_name")
    @classmethod
    def clean_display_name(cls, value):
        if any(unicodedata.category(char) in {"Cc", "Cs", "Cf"} for char in value):
            raise ValueError("Display name contains unsupported characters.")
        return value.strip()


class PasswordChange(BaseModel):
    current_password: SecretStr = Field(min_length=1, max_length=128)
    new_password: SecretStr = Field(min_length=15, max_length=128)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def build_auth(connect, *, session_connect=None):
    open_session_connection = session_connect or connect
    def check_origin(request: Request):
        """Reject browser writes from unexpected origins."""
        check_browser_write(request)

    router = APIRouter(
        prefix="/auth",
        tags=["Authentication"],
        dependencies=[Depends(check_origin)],
    )

    def current_user(request: HTTPConnection):
        if request.scope["type"] == "http":
            check_origin(request)

        token = request.cookies.get(COOKIE_NAME)
        if not token:
            raise HTTPException(401, "Please log in.")

        with open_session_connection() as connection:
            user = connection.execute(
                """
                SELECT u.id, u.email
                FROM app_sessions s
                JOIN app_users u ON u.id = s.user_id
                JOIN approved_emails a ON a.email = u.email AND a.is_approved = TRUE
                WHERE s.token_hash = %s
                  AND s.expires_at > NOW()
                  AND u.is_active = TRUE
                """,
                (hash_token(token),),
            ).fetchone()

        if user is None:
            raise HTTPException(401, "Session expired or invalid.")

        rate_limit_signed_in(request, user)
        return user

    @router.post("/signup", status_code=201)
    def signup(body: Credentials, request: Request):
        # Consistent case-insensitive account lookup for this application.
        email = str(body.email).strip().lower()
        rate_limits.check("signup-account-ip", (email, request.client.host if request.client else ""), 8, 300)
        password_hash = password_hasher.hash(body.password.get_secret_value())

        try:
            with connect() as connection:
                user = connection.execute(
                    """
                    INSERT INTO app_users (email, password_hash)
                    SELECT %s, %s
                    WHERE EXISTS (
                        SELECT 1 FROM approved_emails
                        WHERE email = %s AND is_approved = TRUE
                    )
                    RETURNING id, email
                    """,
                    (email, password_hash, email),
                ).fetchone()
        except UniqueViolation:
            raise HTTPException(
                409, "An account already exists for this email."
            ) from None

        if user is None:
            raise HTTPException(403, "Signup is unavailable for this email. Contact the administrator.")

        return {
            "message": "Account created. Please log in.",
            "user": user,
        }

    @router.post("/login")
    def login(body: Credentials, request: Request, response: Response):
        email = str(body.email).strip().lower()
        rate_limits.check("login-account-ip", (email, request.client.host if request.client else ""), 12, 300)

        with connect() as connection:
            user = connection.execute(
                """
                SELECT u.id, u.email, u.password_hash, u.is_active
                FROM app_users u
                JOIN approved_emails a ON a.email = u.email AND a.is_approved = TRUE
                WHERE u.email = %s
                """,
                (email,),
            ).fetchone()

        # Verify a dummy hash for unknown accounts as well.
        stored_hash = user["password_hash"] if user else dummy_hash
        valid_password, replacement_hash = password_hasher.verify_and_update(
            body.password.get_secret_value(), stored_hash
        )

        if not user or not valid_password or not user["is_active"]:
            raise HTTPException(401, "Invalid email or password.")

        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=SESSION_SECONDS
        )

        with connect() as connection:
            session = connection.execute(
                """
                INSERT INTO app_sessions
                    (token_hash, user_id, expires_at)
                SELECT %s, u.id, %s
                FROM app_users u
                JOIN approved_emails a ON a.email = u.email AND a.is_approved = TRUE
                WHERE u.id = %s AND u.is_active = TRUE AND u.password_hash = %s
                FOR UPDATE OF u
                RETURNING user_id
                """,
                (hash_token(token), expires_at, user["id"], stored_hash),
            ).fetchone()
            if session is None:
                raise HTTPException(401, "Invalid email or password.")
            if replacement_hash:
                connection.execute("UPDATE app_users SET password_hash = %s WHERE id = %s",
                                   (replacement_hash, user["id"]))

            previous = request.cookies.get(COOKIE_NAME)
            if previous:
                connection.execute(
                    "DELETE FROM app_sessions WHERE token_hash = %s",
                    (hash_token(previous),),
                )

        response.set_cookie(
            key=COOKIE_NAME,
            value=token,
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=COOKIE_SECURE,
            samesite="lax",
            path="/",
        )

        return {
            "message": "Login successful.",
            "user": {"id": user["id"], "email": user["email"]},
        }

    @router.get("/me")
    def me(user=Depends(current_user)):
        return {"user": user}

    @router.get("/session")
    def session_status(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        try:
            user = current_user(request)
        except HTTPException as exc:
            if exc.status_code != 401:
                raise
            user = None
        return {"user": user}

    @router.get("/profile")
    def read_profile(user=Depends(current_user)):
        with connect() as connection:
            profile = connection.execute(
                """SELECT display_name, default_property_id, account_role, account_plan
                   FROM app_users WHERE id = %s""",
                (user["id"],),
            ).fetchone()
        if profile is None:
            raise HTTPException(401, "Session expired or invalid.")
        return profile

    @router.post("/profile")
    def save_profile(body: ProfileSettings, user=Depends(current_user)):
        from pms_config import authorized_property

        if body.default_property_id:
            authorized_property(body.default_property_id, user)
        with connect() as connection:
            profile = connection.execute(
                """UPDATE app_users SET display_name = %s, default_property_id = %s
                   WHERE id = %s AND is_active AND EXISTS (
                       SELECT 1 FROM approved_emails a WHERE a.email = app_users.email AND a.is_approved
                   )
                   RETURNING display_name, default_property_id, account_role, account_plan""",
                (body.display_name.strip() or None, body.default_property_id, user["id"]),
            ).fetchone()
        if profile is None:
            raise HTTPException(401, "Session expired or invalid.")
        return profile

    @router.post("/password")
    def change_password(body: PasswordChange, request: Request, user=Depends(current_user)):
        token_hash = hash_token(request.cookies[COOKIE_NAME])
        with connect() as connection:
            account = connection.execute(
                """SELECT u.password_hash FROM app_users u
                   JOIN approved_emails a ON a.email = u.email AND a.is_approved
                   WHERE u.id = %s AND u.is_active AND EXISTS (
                       SELECT 1 FROM app_sessions s WHERE s.user_id = u.id
                       AND s.token_hash = %s AND s.expires_at > NOW()
                   ) FOR UPDATE OF u""",
                (user["id"], token_hash),
            ).fetchone()
            if account is None:
                raise HTTPException(401, "Session expired or invalid.")
            current = body.current_password.get_secret_value()
            replacement = body.new_password.get_secret_value()
            if not password_hasher.verify(current, account["password_hash"]):
                raise HTTPException(400, "Current password is incorrect.")
            if current == replacement:
                raise HTTPException(400, "Choose a different password.")
            connection.execute("UPDATE app_users SET password_hash = %s WHERE id = %s",
                               (password_hasher.hash(replacement), user["id"]))
            connection.execute("DELETE FROM app_sessions WHERE user_id = %s AND token_hash <> %s",
                               (user["id"], token_hash))
        return {"message": "Password updated. Other sessions were signed out."}

    @router.post("/logout")
    def logout(request: Request, response: Response):
        token = request.cookies.get(COOKIE_NAME)

        if token:
            with connect() as connection:
                connection.execute(
                    "DELETE FROM app_sessions WHERE token_hash = %s",
                    (hash_token(token),),
                )

        response.delete_cookie(
            key=COOKIE_NAME,
            path="/",
            secure=COOKIE_SECURE,
            httponly=True,
            samesite="lax",
        )

        return {"message": "Logged out."}

    return router, current_user
