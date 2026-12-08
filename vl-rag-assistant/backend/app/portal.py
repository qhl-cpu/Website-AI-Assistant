"""Application launcher and authenticated, count-only application summaries."""

import json
import logging
import os
import secrets
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse, JSONResponse

from app.admin.knowledge import require_admin
from app.core.config import IS_PRODUCTION
from app.services.follow_up_service import pending_inquiry_count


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


@router.get("", response_class=HTMLResponse)
def home():
    nonce = secrets.token_urlsafe(24)
    page = Path(__file__).with_name("portal.html").read_text(encoding="utf-8")
    return HTMLResponse(page.replace("__CSP_NONCE__", nonce), headers={
        **NO_STORE,
        "Content-Security-Policy": (
            f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
            "connect-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'"
        ),
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    })


@router.get("/links")
def links():
    return JSONResponse({"note_tracker": note_tracker_url()}, headers=NO_STORE)


@router.get("/summary", dependencies=[Depends(require_admin)])
def summary():
    try:
        inquiries = {"count": pending_inquiry_count(), "state": "ready"}
    except Exception:
        logger.error("Inquiry count unavailable")
        inquiries = {"count": None, "state": "unavailable"}
    return JSONResponse({"website_inquiries": inquiries, "note_tracker": note_tracker_count()}, headers=NO_STORE)
