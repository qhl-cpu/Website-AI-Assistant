import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from app.main import app
from app import portal
from app.services import follow_up_service as follow_ups


class PortalTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for replacement in (
            patch.object(follow_ups, "FOLLOW_UP_DB_PATH", Path(directory.name) / "contacts.sqlite3"),
            patch("app.admin.knowledge.KNOWLEDGE_ADMIN_TOKEN", "portal-admin"),
            patch.dict(os.environ, {
                "NOTE_TRACKER_URL": "https://notes.example.test/",
                "NOTE_TRACKER_API_USERNAME": "", "NOTE_TRACKER_API_PASSWORD": "",
                "NOTE_TRACKER_COUNTS_URL": "",
            }),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)
        self.http = TestClient(app)
        self.headers = {"Authorization": "Bearer portal-admin"}

    def test_launcher_requires_login_and_counts_require_authentication(self):
        login = self.http.get("/apps")
        self.assertIn('action="/apps/login"', login.text)
        with patch("app.staff_auth.has_staff_session", return_value=True):
            page = self.http.get("/apps")
        self.assertEqual(page.status_code, 200)
        self.assertIn("private, no-store", page.headers["Cache-Control"])
        self.assertNotIn("__CSP_NONCE__", page.text)
        self.assertIn("frame-ancestors 'none'", page.headers["Content-Security-Policy"])
        self.assertIn('href="/admin/inquiries"', page.text)
        self.assertIn('href="/internal"', page.text)
        self.assertEqual(self.http.get("/apps/links").json(), {"note_tracker": "https://notes.example.test/"})
        self.assertEqual(self.http.get("/apps/summary").status_code, 401)
        self.assertEqual(self.http.get("/apps/summary", headers={"Authorization": "Bearer wrong"}).status_code, 401)

    def test_inquiry_count_follows_board_moves_and_contains_no_contacts(self):
        connection = follow_ups.connect()
        with connection:
            connection.executemany(
                "INSERT INTO follow_ups (session_id,name,email,phone,session_summary,consent_at,created_at) "
                "VALUES (?, 'Private name', 'private@example.test', '', 'Private summary', '2026-12-01', '2026-12-01')",
                [("one",), ("two",)],
            )
        connection.close()
        response = self.http.get("/apps/summary", headers=self.headers)
        self.assertEqual(response.json(), {
            "website_inquiries": {"count": 2, "state": "ready"},
            "note_tracker": {"count": None, "state": "not_connected"},
        })
        self.assertIn("no-store", response.headers["Cache-Control"])
        moved = self.http.patch("/admin/inquiries/status", headers=self.headers, json={
            "session_id": "one", "status": "done", "expected_version": 0,
        })
        self.assertEqual(moved.status_code, 200)
        self.assertEqual(self.http.get("/apps/summary", headers=self.headers).json()["website_inquiries"]["count"], 1)

    def test_partial_failure_preserves_other_count_and_does_not_invent_zero(self):
        with patch.object(portal, "pending_inquiry_count", side_effect=OSError("private database details")), \
             patch.object(portal, "note_tracker_count", return_value={"count": 4, "state": "ready"}):
            response = self.http.get("/apps/summary", headers=self.headers)
        self.assertEqual(response.json(), {
            "website_inquiries": {"count": None, "state": "unavailable"},
            "note_tracker": {"count": 4, "state": "ready"},
        })
        self.assertNotIn("private", response.text)

    def remote_count(self, handler, **env):
        original_client = httpx.Client
        with patch.dict(os.environ, {"NOTE_TRACKER_API_USERNAME": "reader", "NOTE_TRACKER_API_PASSWORD": "secret", **env}), \
             patch.object(portal.httpx, "Client", side_effect=lambda **kwargs: original_client(transport=httpx.MockTransport(handler), **kwargs)):
            return portal.note_tracker_count()

    def test_remote_request_is_authenticated_and_accepts_true_zero(self):
        requests = []
        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"pending_count": 0})
        self.assertEqual(self.remote_count(handler), {"count": 0, "state": "ready"})
        self.assertEqual(str(requests[0].url), "https://notes.example.test/api/notes?summary=followups")
        self.assertTrue(requests[0].headers["authorization"].startswith("Basic "))

    def test_invalid_response_and_redirects_are_unavailable(self):
        for response in (
            httpx.Response(200, json={"pending_count": True}),
            httpx.Response(200, json={"pending_count": -1}),
            httpx.Response(200, json={"pending_count": "3"}),
            httpx.Response(200, text="not json"),
            httpx.Response(200, text="x" * 17000),
            httpx.Response(401),
            httpx.Response(302, headers={"Location": "https://another.example.test/"}),
        ):
            requests = []
            def handler(request):
                requests.append(request)
                return response
            with self.subTest(status=response.status_code, body=response.content[:30]):
                self.assertEqual(self.remote_count(handler), {"count": None, "state": "unavailable"})
                self.assertEqual(len(requests), 1)

    def test_counts_cannot_send_credentials_to_another_host(self):
        def no_request(request):
            self.fail("Credentials must not be sent to another host")
        result = self.remote_count(no_request, NOTE_TRACKER_COUNTS_URL="https://other.example.test/api/notes")
        self.assertEqual(result, {"count": None, "state": "unavailable"})
        with patch.dict(os.environ, {"NOTE_TRACKER_URL": "javascript:alert(1)"}):
            self.assertEqual(portal.note_tracker_url(), portal.DEFAULT_NOTES_URL)


if __name__ == "__main__":
    unittest.main()
