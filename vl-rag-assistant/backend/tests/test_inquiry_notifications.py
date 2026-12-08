import asyncio
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.schemas import FollowUpRequest
from app.services import follow_up_service as follow_ups, inquiry_email_service as notifications


class InquiryNotificationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "inquiries.sqlite3"
        for replacement in (
            patch.object(follow_ups, "FOLLOW_UP_DB_PATH", self.path),
            patch.object(follow_ups, "generate_session_summary", return_value="Visitor asks about BBL pricing."),
            patch("app.main.follow_up_rate_limiter.enabled", False),
            patch.dict(os.environ, {
                "SMTP_HOST": "smtp.example.test", "SMTP_PORT": "465", "SMTP_SECURE": "true",
                "SMTP_USER": "sender@example.test", "SMTP_PASSWORD": "test-secret",
                "INQUIRY_NOTIFICATION_FROM": "Vancouver Laser <sender@example.test>",
                "INQUIRY_NOTIFICATION_TO": "info@vancouverlaser.com",
                "INQUIRY_NOTIFICATION_CC": "marketing@vancouverlaser.com",
                "INQUIRY_BOARD_URL": "https://staff.example.test/admin/inquiries",
            }),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)
        self.smtp_patch = patch.object(notifications.smtplib, "SMTP_SSL")
        self.transport = self.smtp_patch.start()
        self.addCleanup(self.smtp_patch.stop)
        self.smtp = self.transport.return_value.__enter__.return_value
        self.smtp.send_message.return_value = {}
        self.http = TestClient(app)
        self.addCleanup(self.http.close)
        self.payload = {
            "session_id": "visitor-1", "name": "Test Visitor", "email": "visitor@example.com",
            "phone": "+1 (604) 555-0123", "consent": True,
            "history": [{"role": "user", "content": "How much is BBL?"}],
        }

    def queue(self):
        with closing(follow_ups.connect()) as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM inquiry_notifications")]

    def save(self, **changes):
        follow_ups.save_follow_up(FollowUpRequest(**{**self.payload, **changes}))

    def test_form_saves_to_do_and_sends_contact_summary_and_clickable_board_link(self):
        response = self.http.post("/follow-ups", json=self.payload, headers={"Host": "untrusted.example"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"saved": True})
        record = follow_ups.inquiry_page("todo")["items"][0]
        self.assertEqual(record["name"], "Test Visitor")
        self.assertEqual(record["status"], "todo")
        message = self.smtp.send_message.call_args.args[0]
        self.assertEqual(str(message["From"]), "Vancouver Laser <sender@example.test>")
        self.assertEqual(message["To"], "info@vancouverlaser.com")
        self.assertEqual(message["Cc"], "marketing@vancouverlaser.com")
        self.assertEqual(message["Reply-To"], "visitor@example.com")
        self.assertEqual(self.smtp.send_message.call_args.kwargs["to_addrs"], [
            "info@vancouverlaser.com", "marketing@vancouverlaser.com",
        ])
        for subtype in ("plain", "html"):
            body = message.get_body(preferencelist=(subtype,)).get_content()
            for value in (record["name"], record["email"], record["phone"], record["session_summary"]):
                self.assertIn(value, body)
            self.assertIn("https://staff.example.test/admin/inquiries", body)
            self.assertNotIn("untrusted.example", body)
            self.assertNotIn("How much is BBL?", body)  # The saved summary, not the raw transcript.
        self.assertIn('<a href="https://staff.example.test/admin/inquiries">Open Website Inquiries</a>',
                      message.get_body(preferencelist=("html",)).get_content())
        self.assertEqual(self.queue()[0]["state"], "sent")
        self.assertTrue(self.queue()[0]["sent_at"])
        self.smtp.login.assert_called_once_with("sender@example.test", "test-secret")

    def test_repeat_submission_preserves_done_inquiry_and_sends_once(self):
        self.http.post("/follow-ups", json=self.payload)
        follow_ups.move_inquiry("visitor-1", "done", 0)
        self.http.post("/follow-ups", json={**self.payload, "name": "Changed on retry"})
        notifications.deliver_pending_notifications()
        self.smtp.send_message.assert_called_once()
        self.assertEqual(len(self.queue()), 1)
        item = follow_ups.inquiry_page("done")["items"][0]
        self.assertEqual(item["name"], "Test Visitor")

    def test_smtp_failure_preserves_contact_and_retries_saved_summary_after_backoff(self):
        self.smtp.send_message.side_effect = RuntimeError("private SMTP response and address")
        with patch.object(notifications.time, "time", return_value=1000):
            with self.assertLogs(notifications.logger, level="WARNING") as logs:
                response = self.http.post("/follow-ups", json=self.payload)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.queue()[0]["state"], "pending")
            self.assertEqual(self.queue()[0]["next_attempt_at"], 1060)
            notifications.deliver_pending_notifications()
        self.assertEqual(self.smtp.send_message.call_count, 1)
        self.assertNotIn("private SMTP", " ".join(logs.output))
        self.assertEqual(follow_ups.pending_inquiry_count(), 1)
        first_message = self.smtp.send_message.call_args.args[0]
        self.smtp.send_message.side_effect = None
        with patch.object(notifications.time, "time", return_value=1061):
            with patch.object(follow_ups, "generate_session_summary", side_effect=AssertionError("Must reuse saved summary")):
                notifications.deliver_pending_notifications()
        self.assertEqual(self.queue()[0]["state"], "sent")
        self.assertEqual(self.queue()[0]["attempts"], 2)
        self.assertEqual(first_message["Message-ID"], self.smtp.send_message.call_args.args[0]["Message-ID"])

    def test_disabling_or_missing_smtp_keeps_inquiry_queued_until_configured(self):
        for setting in ("INQUIRY_NOTIFICATION_TO", "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"):
            with self.subTest(setting=setting), patch.dict(os.environ, {setting: ""}):
                self.http.post("/follow-ups", json=self.payload)
                self.assertEqual(self.queue()[0]["state"], "pending")
                self.assertEqual(self.queue()[0]["attempts"], 0)
        self.smtp.send_message.assert_not_called()
        notifications.deliver_pending_notifications()
        self.assertEqual(self.queue()[0]["state"], "sent")

    def test_phone_only_and_untrusted_html_render_safely(self):
        self.save(email="", name='<img src=x onerror="alert(1)">')
        with patch.object(follow_ups, "generate_session_summary", return_value="<script>bad()</script>\nInterested in BBL."):
            self.save(session_id="visitor-2")
        notifications.deliver_pending_notifications()
        messages = [call.args[0] for call in self.smtp.send_message.call_args_list]
        self.assertIsNone(messages[0]["Reply-To"])
        html = messages[0].get_body(preferencelist=("html",)).get_content()
        self.assertIn("&lt;img", html)
        self.assertNotIn("<img", html)
        self.assertIn("Not provided", html)
        html = messages[1].get_body(preferencelist=("html",)).get_content()
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)

    def test_starttls_on_non_secure_port_and_sender_defaults_to_smtp_user(self):
        self.save()
        with patch.dict(os.environ, {"SMTP_PORT": "587", "SMTP_SECURE": "false", "INQUIRY_NOTIFICATION_FROM": ""}):
            with patch.object(notifications.smtplib, "SMTP") as transport:
                smtp = transport.return_value.__enter__.return_value
                smtp.send_message.return_value = {}
                notifications.deliver_pending_notifications()
                smtp.starttls.assert_called_once()
                smtp.login.assert_called_once_with("sender@example.test", "test-secret")
                self.assertEqual(smtp.send_message.call_args.args[0]["From"], "sender@example.test")
        self.transport.assert_not_called()

    def test_worker_claim_prevents_parallel_send_and_recovers_expired_claim(self):
        self.save()
        with patch.object(notifications.time, "time", return_value=1000):
            first = notifications.claim_notification()
            self.assertIsNone(notifications.claim_notification())
        with patch.object(notifications.time, "time", return_value=1301):
            second = notifications.claim_notification()
        self.assertNotEqual(first["lease_token"], second["lease_token"])
        notifications.finish_notification(first, sent=True)
        self.assertEqual(self.queue()[0]["state"], "sending")
        notifications.finish_notification(second, sent=True)
        self.assertEqual(self.queue()[0]["state"], "sent")

    def test_old_contacts_are_not_emailed_and_new_submissions_are_enqueued(self):
        with sqlite3.connect(self.path) as connection:
            connection.execute("""CREATE TABLE follow_ups (
                session_id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL,
                phone TEXT NOT NULL, session_summary TEXT NOT NULL,
                consent_at TEXT NOT NULL, created_at TEXT NOT NULL)""")
            connection.execute("INSERT INTO follow_ups VALUES (?, ?, ?, ?, ?, ?, ?)", (
                "old-visitor", "Old Visitor", "old@example.com", "", "Original", "2026-12-01", "2026-12-01",
            ))
        self.assertEqual(self.queue(), [])
        self.save(session_id="old-visitor")
        self.assertEqual(self.queue(), [])
        self.save()
        notifications.deliver_pending_notifications()
        self.smtp.send_message.assert_called_once()
        self.assertEqual(len(follow_ups.list_follow_ups()), 2)

    def test_queue_write_failure_rolls_back_contact_and_reports_storage_failure(self):
        with closing(follow_ups.connect()) as connection, connection:
            connection.execute("""CREATE TRIGGER reject_queue BEFORE INSERT ON inquiry_notifications
                BEGIN SELECT RAISE(ABORT, 'test queue failure'); END""")
        response = self.http.post("/follow-ups", json=self.payload)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(follow_ups.list_follow_ups(), [])
        self.smtp.send_message.assert_not_called()

    def test_partial_recipient_rejection_stays_pending(self):
        self.save()
        self.smtp.send_message.return_value = {"marketing@vancouverlaser.com": (450, b"Try later")}
        notifications.deliver_pending_notifications()
        self.assertEqual(self.queue()[0]["state"], "pending")
        self.assertIsNone(self.queue()[0]["sent_at"])

    def test_bad_configuration_does_not_send_or_lose_saved_inquiry(self):
        for field, value in (
            ("SMTP_PORT", "0"), ("SMTP_PORT", "bad"),
            ("INQUIRY_BOARD_URL", "javascript:alert(1)"),
            ("INQUIRY_BOARD_URL", "http://public.example/admin/inquiries"),
            ("INQUIRY_BOARD_URL", "https://user:pass@staff.example/admin/inquiries"),
            ("INQUIRY_BOARD_URL", "https://staff.example/admin/inquiries?token=secret"),
        ):
            with self.subTest(field=field, value=value), patch.dict(os.environ, {field: value}):
                self.assertEqual(self.http.post("/follow-ups", json=self.payload).status_code, 200)
                self.assertEqual(self.queue()[0]["attempts"], 0)
        self.smtp.send_message.assert_not_called()

    def test_lifespan_starts_worker_and_cancels_it_on_shutdown(self):
        started = Event()
        stopped = Event()

        async def worker():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        with patch("app.main.notification_worker", side_effect=worker):
            with TestClient(app):
                self.assertTrue(started.wait(2))
            self.assertTrue(stopped.wait(2))

    def test_worker_drains_durable_queue_on_startup(self):
        self.save()
        delivered = Event()
        finish = notifications.finish_notification

        def record_delivery(item, *, sent):
            finish(item, sent=sent)
            delivered.set()

        with patch.object(notifications, "finish_notification", side_effect=record_delivery):
            with TestClient(app):
                self.assertTrue(delivered.wait(2))
        self.assertEqual(self.queue()[0]["state"], "sent")


if __name__ == "__main__":
    unittest.main()
