from datetime import date, timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app import staff_auth
from app.main import app
from app.services import chat_analytics as analytics, follow_up_service, rag_service


class ChatAnalyticsTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "analytics.sqlite3"
        self.today = date(2026, 12, 10)
        self.bbl = analytics.Treatment("bbl", "BBL™")

        def use(patcher):
            patcher.start()
            self.addCleanup(patcher.stop)

        use(patch.object(analytics, "CHAT_ANALYTICS_DB_PATH", self.path))
        use(patch.object(analytics, "today", return_value=self.today))
        use(patch.object(follow_up_service, "FOLLOW_UP_DB_PATH", self.path.with_name("staff.sqlite3")))
        use(patch.dict(os.environ, {"STAFF_PORTAL_PASSWORD": "analytics-test-password"}))
        use(patch("app.main.current_knowledge_version", return_value="analytics-test"))
        staff_auth.login_limiter.clear()
        self.http = TestClient(app, base_url="https://testserver")
        self.addCleanup(self.http.close)

    def login(self):
        response = self.http.post("/apps/login", data={
            "password": "analytics-test-password", "next": "/admin/chat-analytics",
        }, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/admin/chat-analytics")

    def get_report(self, start=None, end=None, **params):
        return self.http.get("/admin/chat-analytics/report", params={
            "start": (start or self.today).isoformat(), "end": (end or self.today).isoformat(), **params,
        })

    def test_staff_only_date_ranges_and_aggregated_questions(self):
        yesterday = self.today - timedelta(days=1)
        self.assertEqual(self.get_report().status_code, 401)
        redirect = self.http.get("/admin/chat-analytics", follow_redirects=False)
        self.assertEqual(redirect.status_code, 303)
        self.assertIn("next=%2Fadmin%2Fchat-analytics", redirect.headers["location"])
        self.login()
        page = self.http.get("/admin/chat-analytics")
        self.assertIn("Chat Analytics", page.text)
        self.assertIn("frame-ancestors 'none'", page.headers["content-security-policy"])
        self.assertIn('href="/admin/chat-analytics"', self.http.get("/apps").text)

        session = uuid4()
        analytics.record_turn(session, yesterday, ((self.bbl, "pricing"),))
        analytics.record_turn(session, self.today, ((self.bbl, "pricing"),))
        analytics.record_turn(session, self.today, ((self.bbl, "recovery"),))
        analytics.record_turn(uuid4(), self.today, ((self.bbl, "pricing"),))
        analytics.record_turn(uuid4(), self.today, ((analytics.Treatment("botox", "Botox®"), "overview"),))

        report = self.get_report(start=yesterday)
        self.assertEqual(report.headers["cache-control"], "private, no-store")
        self.assertEqual(report.json()["rows"], [
            {"treatment_key": "bbl", "treatment_name": "BBL™", "questions": 4, "conversations": 2},
            {"treatment_key": "botox", "treatment_name": "Botox®", "questions": 1, "conversations": 1},
        ])
        self.assertEqual(self.get_report().json()["rows"][0]["questions"], 3)
        self.assertEqual(self.get_report(start=yesterday, treatment="bbl").json()["rows"][0], {
            "question": "How much does BBL™ cost?", "questions": 3, "conversations": 2,
        })
        self.assertEqual(self.get_report(start=self.today - timedelta(days=365)).status_code, 422)
        self.assertEqual(self.get_report(start=self.today + timedelta(days=1)).status_code, 422)

    def test_retention_physically_removes_older_rows(self):
        first = analytics.first_retained_day(self.today)
        expired = first - timedelta(days=1)
        with analytics.database() as connection:
            for day in (first, expired):
                connection.execute("INSERT INTO treatment_questions VALUES (?, 'bbl', 'BBL™', 'pricing', 'example', 1)", (day.isoformat(),))
        analytics.purge_existing_database(self.today)
        with analytics.database() as connection:
            days = [row["day"] for row in connection.execute("SELECT day FROM treatment_questions")]
        self.assertEqual(days, [first.isoformat()])

    @patch("app.services.rag_service.find_inline_links", return_value=[])
    @patch("app.services.rag_service.search_chunks", return_value=[])
    @patch("app.services.rag_service.classify_follow_up")
    @patch("app.services.rag_service.client.chat.completions.create")
    def test_real_chat_path_saves_only_valid_catalog_topics_after_version_retry(
        self, completion, follow_up, _search, _links,
    ):
        follow_up.return_value = rag_service.FollowUpAssessment(
            contact_preference="unspecified", previous_offer="none", offer_evidence="",
            reason="none", evidence="", treatment_questions=[],
        )
        completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({
                "answer": "Here is pricing information.", "next_question": None, "booking_route": "none", "booking_invitation": None,
                "treatment_topics": [
                    {"treatment_number": 1, "topic": "pricing"},
                    {"treatment_number": 1, "topic": "overview"},
                    {"treatment_number": 800, "topic": "pricing"},
                ],
            }),
        ))])
        analytics_id, session_id = str(uuid4()), "normal-chat-" + str(uuid4())
        original_message = "BBL价格是多少？ My email is sample-visitor@example.com"
        with (
            patch.object(analytics, "treatment_catalog", return_value=(self.bbl,)),
            patch("app.main.current_knowledge_version", side_effect=["old", "new", "new"]),
        ):
            response = self.http.post("/chat", json={
                "message": original_message, "session_id": session_id,
                "analytics_id": analytics_id, "knowledge_version": "old",
            })
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("analytics_topics", response.json())
        self.assertEqual(completion.call_count, 2)
        self.assertEqual(analytics.report(self.today, self.today)[0]["questions"], 1)
        self.assertEqual(analytics.report(self.today, self.today, "bbl")[0]["question"], "How much does BBL™ cost?")
        database_bytes = self.path.read_bytes()
        for private in (original_message, "sample-visitor@example.com", analytics_id, session_id):
            self.assertNotIn(private.encode(), database_bytes)

    def test_catalog_uses_only_published_treatment_pages_and_joins_duplicate_chunks(self):
        treatment = {"title": "Sofwave™", "url": "https://www.vancouverlaser.com/treatments/face-treatments/sofwave/",
                     "status": "publish", "post_type": "treatment"}
        catalog = analytics.build_treatment_catalog([
            treatment,
            {**treatment, "section_type": "overview", "text": "Treatment Or Concern Name: Sofwave Ultrasound"},
            {**treatment, "status": "draft", "url": treatment["url"].replace("sofwave", "draft")},
            {**treatment, "url": "https://example.com/treatments/not-clinic/"},
            {**treatment, "url": "https://www.vancouverlaser.com/treatments/"},
        ])
        self.assertEqual(catalog, (analytics.Treatment("sofwave", "Sofwave™", ("Sofwave Ultrasound",)),))


if __name__ == "__main__":
    unittest.main()
