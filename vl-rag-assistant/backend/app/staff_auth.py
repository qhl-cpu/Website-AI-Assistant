"""Persistent, revocable staff sessions shared by the app home and staff tools."""

from contextlib import closing
import hashlib
import hmac
import os
import secrets
import time
from urllib.parse import urlsplit

from fastapi import Header, HTTPException, Request
from fastapi.responses import RedirectResponse

from app.core import config
from app.services import follow_up_service
from app.services.rate_limiter import InMemorySlidingWindowRateLimiter, RateLimitRule


SESSION_SECONDS = 20 * 60 * 60
COOKIE_NAME = "vl_staff_session"
login_limiter = InMemorySlidingWindowRateLimiter(
    visitor_rules=(), ip_rules=(RateLimitRule("staff-login", 10, 600),),
)


def workspace_password() -> str:
    return os.getenv("STAFF_PORTAL_PASSWORD", "").strip() or config.KNOWLEDGE_ADMIN_TOKEN


def credential_version() -> str:
    return hmac.new(workspace_password().encode(), b"vl-staff-session-v1", hashlib.sha256).hexdigest()


def connect():
    connection = follow_up_service.connect()
    with connection:
        connection.execute("""CREATE TABLE IF NOT EXISTS staff_sessions (
            token_hash TEXT PRIMARY KEY,
            expires_at INTEGER NOT NULL,
            credential_version TEXT NOT NULL
        )""")
    return connection


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    url = urlsplit(str(request.url))
    # Production ingress terminates HTTPS before forwarding HTTP to Uvicorn.
    # Use the public HTTPS scheme, matching Secure-cookie policy, while still
    # requiring the exact request authority. Never trust X-Forwarded-Host or
    # arbitrary forwarded protocol values to choose an accepted origin.
    scheme = "https" if config.IS_PRODUCTION else url.scheme
    expected_origin = f"{scheme}://{url.netloc}"
    if request.headers.get("sec-fetch-site") == "cross-site" or (
        origin and origin != expected_origin
    ):
        raise HTTPException(403, "Please sign in or make changes from this website.")


def has_staff_session(request: Request) -> bool:
    token = request.cookies.get(COOKIE_NAME, "")
    if not workspace_password() or len(token) != 43:
        return False
    try:
        with closing(connect()) as connection:
            record = connection.execute(
                "SELECT expires_at, credential_version FROM staff_sessions WHERE token_hash = ?",
                (token_hash(token),),
            ).fetchone()
        return bool(record and record["expires_at"] > time.time() and secrets.compare_digest(
            record["credential_version"], credential_version(),
        ))
    except Exception:
        raise HTTPException(503, "Staff sign-in is temporarily unavailable. Please try again.") from None


def require_session(request: Request) -> None:
    if not has_staff_session(request):
        raise HTTPException(401, "Please sign in at the app home.")
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        same_origin(request)
        if request.headers.get("x-staff-request") != "1":
            raise HTTPException(403, "Please make changes from the staff app.")


def require_inquiry_access(request: Request, authorization: str = Header(default="")) -> None:
    # Existing API integrations may continue using their admin bearer token.
    # A staff cookie does not grant access to either knowledge administration API.
    from app.admin.knowledge import require_admin, require_enabled
    require_enabled()
    if authorization:
        require_admin(authorization)
    else:
        require_session(request)


def redirect_to_login(path: str = "/apps"):
    # Only fixed local destinations are used by callers.
    from urllib.parse import urlencode
    target = "/apps" if path == "/apps" else "/apps?" + urlencode({"next": path})
    return RedirectResponse(target, status_code=303, headers={"Cache-Control": "private, no-store"})


def safe_next(value: str) -> str:
    return value if value in {"/apps", "/internal", "/admin/inquiries"} else "/apps"


def secure_cookie(request: Request) -> bool:
    return config.IS_PRODUCTION or urlsplit(str(request.url)).scheme == "https"


def create_session(request: Request, destination: str):
    token = secrets.token_urlsafe(32)
    expires = int(time.time()) + SESSION_SECONDS
    try:
        with closing(connect()) as connection, connection:
            connection.execute("DELETE FROM staff_sessions WHERE expires_at <= ?", (int(time.time()),))
            # Signing in again revokes this browser's previous session.
            connection.execute("DELETE FROM staff_sessions WHERE token_hash = ?", (token_hash(request.cookies.get(COOKIE_NAME, "")),))
            connection.execute("INSERT INTO staff_sessions VALUES (?, ?, ?)", (
                token_hash(token), expires, credential_version(),
            ))
    except Exception:
        raise HTTPException(503, "Staff sign-in is temporarily unavailable. Please try again.") from None
    response = RedirectResponse(safe_next(destination), status_code=303, headers={"Cache-Control": "private, no-store"})
    response.set_cookie(COOKIE_NAME, token, max_age=SESSION_SECONDS, expires=SESSION_SECONDS,
                        path="/", httponly=True, secure=secure_cookie(request), samesite="lax")
    return response


def logout(request: Request):
    same_origin(request)
    try:
        with closing(connect()) as connection, connection:
            connection.execute("DELETE FROM staff_sessions WHERE token_hash = ?", (token_hash(request.cookies.get(COOKIE_NAME, "")),))
    except Exception:
        raise HTTPException(503, "Could not sign out. Please try again.") from None
    response = RedirectResponse("/apps", status_code=303, headers={"Cache-Control": "private, no-store"})
    response.delete_cookie(COOKIE_NAME, path="/", httponly=True, secure=secure_cookie(request), samesite="lax")
    return response
