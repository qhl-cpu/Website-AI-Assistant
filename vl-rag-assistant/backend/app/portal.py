"""Application launcher and authenticated, count-only application summaries."""

import json
import logging
import os
import secrets
from html import escape
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app.core.config import IS_PRODUCTION
from app.services.follow_up_service import pending_inquiry_count
from app import staff_auth


router = APIRouter(prefix="/apps", include_in_schema=False)
logger = logging.getLogger(__name__)
NO_STORE = {"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex, nofollow"}
DEFAULT_NOTES_URL = "https://notes.vancouverlaser.com/"


def allowed_app_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        return bool(url.hostname and not url.username and not url.password and (
            url.scheme == "https" or (
                not IS_PRODUCTION and url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
            )
        ))
    except ValueError:
        return False


def note_tracker_url() -> str:
    configured = os.getenv("NOTE_TRACKER_URL", "").strip() or DEFAULT_NOTES_URL
    return configured if allowed_app_url(configured) else DEFAULT_NOTES_URL


def note_tracker_count() -> dict:
    """Read a small aggregate response; credentials never reach the browser."""
    username = os.getenv("NOTE_TRACKER_API_USERNAME", "").strip()
    password = os.getenv("NOTE_TRACKER_API_PASSWORD", "")
    if not username or not password:
        return {"count": None, "state": "not_connected"}
    endpoint = os.getenv("NOTE_TRACKER_COUNTS_URL", "").strip() or urljoin(
        note_tracker_url(), "/api/notes?summary=followups"
    )
    # The summary endpoint must belong to the linked app. Never follow redirects
    # with credentials or fetch arbitrary URLs supplied by a browser request.
    if not allowed_app_url(endpoint) or urlsplit(endpoint).netloc != urlsplit(note_tracker_url()).netloc:
        return {"count": None, "state": "unavailable"}
    auth = httpx.BasicAuth(username, password)
    try:
        with httpx.Client(timeout=4, follow_redirects=False) as client:
            with client.stream("GET", endpoint, auth=auth, headers={"Accept": "application/json"}) as response:
                response.raise_for_status()
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > 16384:
                        raise ValueError("Summary response is too large.")
                count = json.loads(body)["pending_count"]
                if type(count) is not int or count < 0:
                    raise ValueError("Invalid pending count.")
                return {"count": count, "state": "ready"}
    except Exception:
        # Do not log remote bodies, credentials, or patient information.
        logger.warning("Note Tracker count unavailable")
        return {"count": None, "state": "unavailable"}


def html_page(filename: str, replacements=None, status_code=200):
    nonce = secrets.token_urlsafe(24)
    page = Path(__file__).with_name(filename).read_text(encoding="utf-8")
    for key, value in (replacements or {}).items():
        page = page.replace(key, escape(value, quote=True))
    return HTMLResponse(page.replace("__CSP_NONCE__", nonce), status_code=status_code, headers={
        **NO_STORE,
        "Content-Security-Policy": (
            f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
            "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        ),
        "Referrer-Policy": "same-origin",
        "X-Content-Type-Options": "nosniff",
    })


def login_page(destination="/apps", error="", status_code=200):
    return html_page("staff_login.html", {"__NEXT__": staff_auth.safe_next(destination), "__ERROR__": error}, status_code)


@router.get("", response_class=HTMLResponse)
def home(request: Request):
    if not staff_auth.has_staff_session(request):
        return login_page(request.query_params.get("next", "/apps"))
    return html_page("portal.html")


@router.post("/login")
async def login(request: Request):
    staff_auth.same_origin(request)
    # Reuse the backend's trusted-ingress handling for per-client rate limits.
    from app.main import get_client_ip
    decision = staff_auth.login_limiter.check("", get_client_ip(request))
    if not decision.allowed:
        response = login_page(error="Too many sign-in attempts. Please try again later.", status_code=429)
        response.headers["Retry-After"] = str(decision.retry_after_seconds)
        return response
    if not staff_auth.workspace_password():
        return login_page(error="Staff sign-in has not been configured.", status_code=503)
    if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Use the sign-in form.")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 4096:
            raise HTTPException(413, "Sign-in form is too large.")
    fields = parse_qs(body.decode("utf-8", errors="replace"))
    password = fields.get("password", [""])[0]
    destination = staff_auth.safe_next(fields.get("next", ["/apps"])[0])
    if not secrets.compare_digest(password.encode(), staff_auth.workspace_password().encode()):
        return login_page(destination, "Incorrect password. Please try again.", 401)
    return staff_auth.create_session(request, destination)


@router.post("/logout")
def logout(request: Request):
    return staff_auth.logout(request)


@router.get("/session", dependencies=[Depends(staff_auth.require_session)])
def session():
    return JSONResponse({"authenticated": True}, headers=NO_STORE)


@router.get("/links")
def links():
    return JSONResponse({"note_tracker": note_tracker_url()}, headers=NO_STORE)


@router.get("/summary", dependencies=[Depends(staff_auth.require_inquiry_access)])
def summary():
    try:
        inquiries = {"count": pending_inquiry_count(), "state": "ready"}
    except Exception:
        logger.error("Inquiry count unavailable")
        inquiries = {"count": None, "state": "unavailable"}
    return JSONResponse({"website_inquiries": inquiries, "note_tracker": note_tracker_count()}, headers=NO_STORE)
