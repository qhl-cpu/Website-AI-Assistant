"""Private staff board for consented website follow-up requests."""

import logging
import secrets
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from app import staff_auth
from app.admin.knowledge import require_enabled
from app.services import follow_up_service as follow_ups


router = APIRouter(prefix="/admin/inquiries", include_in_schema=False)
logger = logging.getLogger(__name__)
NO_STORE = {"Cache-Control": "no-store"}


class MoveInquiry(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    status: Literal["todo", "done"]
    expected_version: int = Field(ge=0)


@router.get("", dependencies=[Depends(require_enabled)], response_class=HTMLResponse)
def board_page(request: Request):
    if not staff_auth.has_staff_session(request):
        return staff_auth.redirect_to_login("/admin/inquiries")
    nonce = secrets.token_urlsafe(24)
    page = Path(__file__).with_name("inquiries.html").read_text(encoding="utf-8")
    return HTMLResponse(page.replace("__CSP_NONCE__", nonce), headers={
        **NO_STORE,
        "Content-Security-Policy": (
            f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
            "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        ),
        "Referrer-Policy": "same-origin",
        "X-Content-Type-Options": "nosniff",
    })


@router.get("/items", dependencies=[Depends(staff_auth.require_inquiry_access)])
def items(
    status: Literal["todo", "done"] = "todo",
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    try:
        return JSONResponse(follow_ups.inquiry_page(status, limit, offset), headers=NO_STORE)
    except Exception:
        logger.error("Inquiry board storage unavailable")
        raise HTTPException(503, "Inquiries could not be loaded. Please try again.") from None


@router.patch("/status", dependencies=[Depends(staff_auth.require_inquiry_access)])
def change_status(request: MoveInquiry):
    try:
        item = follow_ups.move_inquiry(request.session_id, request.status, request.expected_version)
    except follow_ups.InquiryNotFound:
        raise HTTPException(404, "This inquiry no longer exists. Refresh the board.") from None
    except follow_ups.InquiryConflict:
        raise HTTPException(409, "This inquiry has changed. Refresh the board before moving it.") from None
    except Exception:
        logger.error("Inquiry status storage unavailable")
        raise HTTPException(503, "The move could not be confirmed. Refresh the board before retrying.") from None
    return JSONResponse({"item": item}, headers=NO_STORE)
