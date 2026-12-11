"""Staff access to aggregate public chat analytics."""

from datetime import date
import logging
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app import staff_auth
from app.portal import NO_STORE, html_page
from app.services import chat_analytics


router = APIRouter(prefix="/admin/chat-analytics", include_in_schema=False)
logger = logging.getLogger(__name__)


@router.get("", response_class=HTMLResponse)
def analytics_page(request: Request):
    if not staff_auth.has_staff_session(request):
        return staff_auth.redirect_to_login("/admin/chat-analytics")
    today = chat_analytics.today()
    return html_page("chat_analytics.html", {
        "__TODAY__": today.isoformat(),
        "__EARLIEST__": chat_analytics.first_retained_day(today).isoformat(),
    })


@router.get("/report", dependencies=[Depends(staff_auth.require_session)])
def analytics_report(
    start: date, end: date,
    treatment: str | None = Query(default=None, max_length=120, pattern=r"^[a-z0-9-]+$"),
):
    today = chat_analytics.today()
    if not chat_analytics.first_retained_day(today) <= start <= end <= today:
        raise HTTPException(422, "Choose a valid date range within the last 365 days.")
    try:
        rows = chat_analytics.report(start, end, treatment)
    except (OSError, sqlite3.Error):
        logger.warning("Chat analytics report unavailable")
        raise HTTPException(503, "Chat analytics could not be loaded. Try again shortly.") from None
    return JSONResponse({"rows": rows}, headers=NO_STORE)
