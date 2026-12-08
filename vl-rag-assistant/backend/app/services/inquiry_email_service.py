"""SMTP handoff notifications, using the same settings as vl-booking."""

import asyncio
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import format_datetime, getaddresses
from hashlib import sha256
from html import escape
import logging
import os
import secrets
import smtplib
import ssl
import time
from urllib.parse import urlsplit

from app.core.config import IS_PRODUCTION
from app.services.follow_up_service import connect


logger = logging.getLogger(__name__)
DEFAULT_BOARD_URL = (
    "https://vancouver-laser-api.yellowdesert-40ea49d6.westus2.azurecontainerapps.io/admin/inquiries"
)


@dataclass(frozen=True)
class EmailSettings:
    host: str
    port: int
    secure: bool
    username: str
    password: str
    sender: str
    to: str
    cc: str
    board_url: str


def email_settings() -> EmailSettings | None:
    to = os.getenv("INQUIRY_NOTIFICATION_TO", "info@vancouverlaser.com").strip()
    host = os.getenv("SMTP_HOST", "").strip()
    username = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    if not to or not all((host, username, password)):
        return None
    port = int(os.getenv("SMTP_PORT", "587").strip() or "587")
    if not 1 <= port <= 65535:
        raise ValueError("Invalid SMTP port.")
    board_url = os.getenv("INQUIRY_BOARD_URL", "").strip() or DEFAULT_BOARD_URL
    url = urlsplit(board_url)
    if not (url.hostname and not url.username and not url.password and not url.query
            and not url.fragment and url.path.rstrip("/") == "/admin/inquiries" and (
                url.scheme == "https" or (not IS_PRODUCTION and url.scheme == "http"
                                          and url.hostname in {"localhost", "127.0.0.1", "::1"})
            )):
        raise ValueError("Invalid Website Inquiries URL.")
    return EmailSettings(
        host=host, port=port,
        secure=os.getenv("SMTP_SECURE", "false").strip().lower() == "true",
        username=username, password=password,
        sender=os.getenv("INQUIRY_NOTIFICATION_FROM", "").strip() or username,
        to=to, cc=os.getenv("INQUIRY_NOTIFICATION_CC", "marketing@vancouverlaser.com").strip(),
        board_url=board_url,
    )


def build_notification(item: dict, settings: EmailSettings) -> EmailMessage:
    message = EmailMessage()
    message["From"] = settings.sender
    message["To"] = settings.to
    if settings.cc:
        message["Cc"] = settings.cc
    if item["email"]:
        # Reply directly to the visitor, as in vl-booking. Keep user data out of other headers.
        message["Reply-To"] = item["email"]
    message["Subject"] = "New website inquiry — Vancouver Laser"
    message["Date"] = format_datetime(datetime.fromisoformat(item["created_at"]))
    identifier = sha256(item["session_id"].encode()).hexdigest()
    message["Message-ID"] = f"<website-inquiry-{identifier}@vancouverlaser.com>"
    fields = (
        ("Name", item["name"]), ("Email", item["email"] or "Not provided"),
        ("Phone", item["phone"] or "Not provided"), ("Received (UTC)", item["created_at"]),
    )
    message.set_content("\n".join([
        "New website inquiry", "Saved to Website Inquiry To Do.", "",
        *(f"{label}: {value}" for label, value in fields), "",
        "Chat history summary", item["session_summary"], "",
        f"Open Website Inquiries: {settings.board_url}",
    ]))
    rows = "".join(f"<tr><th>{escape(label)}</th><td>{escape(value)}</td></tr>" for label, value in fields)
    message.add_alternative(
        "<h2>New website inquiry</h2><p>Saved to Website Inquiry To Do.</p>"
        '<table cellpadding="6" cellspacing="0" style="border-collapse:collapse;text-align:left">'
        f"{rows}</table><h3>Chat history summary</h3>"
        f'<p style="white-space:pre-wrap">{escape(item["session_summary"])}</p>'
        f'<p><a href="{escape(settings.board_url, quote=True)}">Open Website Inquiries</a></p>',
        subtype="html",
    )
    return message


def send_notification(item: dict, settings: EmailSettings) -> None:
    message = build_notification(item, settings)
    recipients = [address for _, address in getaddresses([settings.to, settings.cc]) if address]
    transport = smtplib.SMTP_SSL if settings.secure else smtplib.SMTP
    options = {"timeout": 15}
    context = ssl.create_default_context()
    if settings.secure:
        options["context"] = context
    with transport(settings.host, settings.port, **options) as smtp:
        if not settings.secure:
            smtp.starttls(context=context)
        smtp.login(settings.username, settings.password)
        refused = smtp.send_message(message, to_addrs=recipients)
        if refused:
            raise smtplib.SMTPException("Some notification recipients were refused.")


def claim_notification(session_id: str | None = None) -> dict | None:
    now = time.time()
    with closing(connect()) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT n.session_id FROM inquiry_notifications n JOIN follow_ups f USING (session_id) "
            "WHERE ((n.state = 'pending' AND n.next_attempt_at <= ?) "
            "OR (n.state = 'sending' AND n.lease_until <= ?)) "
            "AND (? IS NULL OR n.session_id = ?) ORDER BY n.next_attempt_at, f.created_at LIMIT 1",
            (now, now, session_id, session_id),
        ).fetchone()
        if row is None:
            return None
        token = secrets.token_hex(16)
        connection.execute(
            "UPDATE inquiry_notifications SET state = 'sending', attempts = attempts + 1, "
            "lease_token = ?, lease_until = ? WHERE session_id = ?",
            (token, now + 300, row["session_id"]),
        )
        return dict(connection.execute(
            "SELECT f.*, n.attempts, n.lease_token FROM follow_ups f "
            "JOIN inquiry_notifications n USING (session_id) WHERE f.session_id = ?",
            (row["session_id"],),
        ).fetchone())


def finish_notification(item: dict, *, sent: bool) -> None:
    delay = min(3600, 60 * 2 ** min(item["attempts"] - 1, 6))
    with closing(connect()) as connection, connection:
        connection.execute(
            "UPDATE inquiry_notifications SET state = ?, next_attempt_at = ?, sent_at = ?, "
            "lease_token = NULL, lease_until = 0 WHERE session_id = ? AND lease_token = ?",
            ("sent" if sent else "pending", time.time() + delay,
             datetime.now(timezone.utc).isoformat() if sent else None,
             item["session_id"], item["lease_token"]),
        )


def deliver_pending_notifications(session_id: str | None = None, limit: int = 20) -> None:
    """Failures leave the saved inquiry intact and retryable, including after restart."""
    try:
        settings = email_settings()
        if settings is None:
            return
        for _ in range(limit):
            item = claim_notification(session_id)
            if item is None:
                break
            try:
                send_notification(item, settings)
            except Exception:
                # SMTP exceptions can contain addresses/credentials. Never log their details.
                logger.warning("Website inquiry email unavailable; notification queued for retry")
                finish_notification(item, sent=False)
            else:
                finish_notification(item, sent=True)
    except Exception:
        # Background mail/storage errors must not change a successful form response.
        logger.error("Website inquiry notification processing unavailable")


async def notification_worker() -> None:
    while True:
        await asyncio.to_thread(deliver_pending_notifications)
        await asyncio.sleep(30)
