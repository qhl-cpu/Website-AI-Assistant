import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.services import follow_up_service as follow_ups


class InquiryBoardTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "inquiries.sqlite3"
        for replacement in (
            patch.dict(os.environ, {"INQUIRY_NOTIFICATION_TO": ""}),
            patch.object(follow_ups, "FOLLOW_UP_DB_PATH", self.db_path),
            patch("app.admin.knowledge.KNOWLEDGE_ADMIN_TOKEN", "board-admin"),
            patch("app.main.follow_up_rate_limiter.enabled", False),
            patch.object(follow_ups, "generate_session_summary", return_value="Interested in BBL pricing."),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)
        self.http = TestClient(app)
        self.headers = {"Authorization": "Bearer board-admin"}
        self.payload = {
            "session_id": "inquiry-1", "name": "Test Visitor", "email": "visitor@example.com",
            "phone": "", "consent": True,
        }

    def submit(self, **overrides):
        response = self.http.post("/follow-ups", json={**self.payload, **overrides})
        self.assertEqual(response.status_code, 200)

    def page(self, status="todo", **params):
        response = self.http.get("/admin/inquiries/items", params={"status": status, **params}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return response.json()

    def move(self, status="done", version=0, session_id="inquiry-1"):
        return self.http.patch("/admin/inquiries/status", headers=self.headers, json={
            "session_id": session_id, "status": status, "expected_version": version,
        })

    def test_new_public_submission_automatically_enters_to_do(self):
        self.submit()
        todo = self.page()
        self.assertEqual(todo["counts"], {"todo": 1, "done": 0})
        self.assertEqual(todo["items"][0]["status"], "todo")
        self.assertEqual(todo["items"][0]["status_version"], 0)
        self.assertIsNone(todo["items"][0]["completed_at"])
        self.assertEqual(self.page("done")["items"], [])

    def test_completed_move_persists_and_submission_retry_does_not_reset_it(self):
        self.submit()
        response = self.move()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        completed = response.json()["item"]
        self.assertTrue(completed["completed_at"])
        self.assertEqual(completed["status_version"], 1)
        self.assertEqual(self.move().json()["item"], completed)
        self.submit(name="Retry must not replace original")
        self.assertEqual(self.page()["counts"], {"todo": 0, "done": 1})
        self.assertEqual(self.page("done")["items"], [completed])

        reopened = self.move("todo", 1).json()["item"]
        self.assertIsNone(reopened["completed_at"])
        for field in ("name", "email", "phone", "session_summary", "consent_at", "created_at"):
            self.assertEqual(reopened[field], completed[field])
        self.assertEqual(self.page()["counts"], {"todo": 1, "done": 0})

    def test_stale_tab_cannot_overwrite_a_reopened_inquiry(self):
        self.submit()
        self.assertEqual(self.move("done", 0).status_code, 200)
        self.assertEqual(self.move("todo", 1).status_code, 200)
        self.assertEqual(self.move("done", 0).status_code, 409)
        self.assertEqual(self.page()["items"][0]["status_version"], 2)

    def test_old_database_is_upgraded_without_losing_contacts(self):
        with sqlite3.connect(self.db_path) as connection:
            connection.execute("""CREATE TABLE follow_ups (
                session_id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL,
                phone TEXT NOT NULL, session_summary TEXT NOT NULL,
                consent_at TEXT NOT NULL, created_at TEXT NOT NULL)""")
            connection.execute("INSERT INTO follow_ups VALUES (?, ?, ?, ?, ?, ?, ?)", (
                "old/session", "Existing Visitor", "old@example.com", "", "Original summary", "2026-12-01", "2026-12-01",
            ))
        record = self.page()["items"][0]
        self.assertEqual(record["session_summary"], "Original summary")
        self.assertEqual(record["status"], "todo")
        self.assertEqual(record["status_version"], 0)
        self.assertEqual(self.move(session_id="old/session").status_code, 200)
        self.submit()
        self.assertEqual(self.page()["counts"], {"todo": 1, "done": 1})

    def test_counts_cover_all_pages_and_pagination_is_stable(self):
        connection = follow_ups.connect()
        with connection:
            connection.executemany(
                "INSERT INTO follow_ups (session_id, name, email, phone, session_summary, consent_at, created_at) "
                "VALUES (?, 'Visitor', 'visitor@example.com', '', 'Summary', '2026-12-01', '2026-12-01')",
                [(f"item-{index:03d}",) for index in range(105)],
            )
        connection.close()
        first = self.page(limit=100)
        second = self.page(limit=100, offset=100)
        self.assertEqual(first["counts"], {"todo": 105, "done": 0})
        self.assertTrue(first["has_more"])
        self.assertFalse(second["has_more"])
        ids = [item["session_id"] for item in first["items"] + second["items"]]
        self.assertEqual(len(set(ids)), 105)
        self.assertEqual(ids, sorted(ids))

    def test_page_is_a_private_shell_and_data_and_moves_require_admin(self):
        self.submit()
        with patch("app.staff_auth.has_staff_session", return_value=True):
            page = self.http.get("/admin/inquiries")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["Cache-Control"], "no-store")
        self.assertIn("frame-ancestors 'none'", page.headers["Content-Security-Policy"])
        self.assertNotIn("__CSP_NONCE__", page.text)
        self.assertNotIn("visitor@example.com", page.text)
        for headers in ({}, {"Authorization": "Bearer employee-token"}):
            self.assertEqual(self.http.get("/admin/inquiries/items", headers=headers).status_code, 401)
            self.assertEqual(self.http.patch("/admin/inquiries/status", headers=headers, json={
                "session_id": "inquiry-1", "status": "done", "expected_version": 0,
            }).status_code, 401)
        with patch("app.admin.knowledge.KNOWLEDGE_ADMIN_TOKEN", ""):
            self.assertEqual(self.http.get("/admin/inquiries", follow_redirects=False).status_code, 303)
            self.assertEqual(self.http.get("/admin/inquiries/items", headers=self.headers).status_code, 404)

    def test_unknown_or_invalid_moves_do_not_create_or_corrupt_records(self):
        self.assertEqual(self.move().status_code, 404)
        self.submit()
        for changes in ({"status": "deleted"}, {"expected_version": -1}, {"session_id": ""}):
            response = self.http.patch("/admin/inquiries/status", headers=self.headers, json={
                "session_id": "inquiry-1", "status": "done", "expected_version": 0, **changes,
            })
            self.assertEqual(response.status_code, 422)
        self.assertEqual(self.page()["counts"], {"todo": 1, "done": 0})

    def test_storage_failure_does_not_report_a_successful_move(self):
        with patch.object(follow_ups, "move_inquiry", side_effect=OSError("private details")):
            response = self.move()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private details", response.text)
        self.assertNotIn("item", response.json())


if __name__ == "__main__":
    unittest.main()
