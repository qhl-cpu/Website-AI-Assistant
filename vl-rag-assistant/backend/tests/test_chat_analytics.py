from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from pymongo.errors import ServerSelectionTimeoutError

from app import staff_auth
from app.main import app
from app.services.documentdb_analytics import DocumentDBAnalytics
from app.services import chat_analytics as analytics, follow_up_service, rag_service


class MultiTopicChecks:
    def test_overlapping_topics_share_one_question_per_treatment_and_turn(self):
        visitor = uuid4()
        yesterday = self.today - timedelta(days=1)
        sofwave = analytics.Treatment("sofwave", "Sofwave™")
        analytics.record_turn(visitor, yesterday, ((self.bbl, "sessions"),))
        analytics.record_turn(visitor, self.today, (
            (self.bbl, "sessions"), (self.bbl, "suitability"), (self.bbl, "sessions"),
            (sofwave, "pricing"), (sofwave, "booking"),
        ))
        analytics.record_turn(visitor, self.today, ((self.bbl, "suitability"), (self.bbl, "sessions")))
        analytics.record_turn(uuid4(), self.today, ((self.bbl, "suitability"),))
        self.assertEqual(analytics.report(yesterday, self.today), [
            {"treatment_key": "bbl", "treatment_name": "BBL™", "questions": 4, "conversations": 2},
            {"treatment_key": "sofwave", "treatment_name": "Sofwave™", "questions": 1, "conversations": 1},
        ])
        self.assertEqual(analytics.report(yesterday, self.today, "bbl"), [
            {"question": "How many BBL™ sessions are usually needed?", "questions": 3, "conversations": 1},
            {"question": "Who is BBL™ suitable for?", "questions": 3, "conversations": 2},
        ])
        self.assertEqual(analytics.report(yesterday, self.today, "sofwave"), [
            {"question": "How do I book a consultation for Sofwave™?", "questions": 1, "conversations": 1},
            {"question": "How much does Sofwave™ cost?", "questions": 1, "conversations": 1},
        ])


class ChatAnalyticsTests(MultiTopicChecks, unittest.TestCase):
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
        use(patch.object(analytics, "document_store", None))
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

    def test_unconfigured_documentdb_never_falls_back_to_sqlite(self):
        with patch.object(analytics, "document_store", DocumentDBAnalytics("")):
            analytics.record_turn(uuid4(), self.today, ((self.bbl, "overview"),))
            self.login()
            self.assertEqual(self.get_report().status_code, 503)
        self.assertFalse(self.path.exists())

    def test_documentdb_reconnects_after_failed_initialization(self):
        store = DocumentDBAnalytics("mongodb://localhost")
        self.addCleanup(store.close)
        with (
            patch("app.services.documentdb_analytics.monotonic") as clock,
            patch("app.services.documentdb_analytics.MongoClient") as client,
        ):
            clock.return_value = 1
            client.side_effect = ServerSelectionTimeoutError("unavailable")
            for _ in range(3):
                with self.assertRaises(analytics.STORAGE_ERRORS):
                    store.collection()
            self.assertEqual(client.call_count, 1)
            client.side_effect = None
            clock.return_value = 7
            store.collection()
            store.collection()
            self.assertEqual(client.call_count, 2)
            kwargs = client.call_args.kwargs
            self.assertTrue(kwargs["tls"])
            self.assertFalse(kwargs["tlsAllowInvalidCertificates"])
            self.assertFalse(kwargs["tlsAllowInvalidHostnames"])
            self.assertFalse(kwargs["retryWrites"])

    @patch("app.main.require_knowledge_indexes")
    @patch("app.main.get_qdrant_client")
    def test_database_outage_does_not_disable_chat_or_expose_credentials(self, _client, _indexes):
        store = DocumentDBAnalytics("mongodb://example.invalid")
        failure = ServerSelectionTimeoutError("private connection details")
        reply = {
            "answer": "A test answer", "sources": [], "inline_links": [],
            "request_contact": False, "show_booking": False,
            "analytics_topics": ((self.bbl, "pricing"),),
        }
        self.login()
        with (
            patch.object(analytics, "document_store", store),
            patch.object(store, "_connect", side_effect=failure),
            patch("app.main.IS_PRODUCTION", True),
            patch("app.main.answer_question", return_value=reply),
            self.assertLogs("app", level="WARNING") as logs,
        ):
            self.assertEqual(self.http.get("/ready").status_code, 200)
            chat = self.http.post("/chat", json={"message": "BBL price?", "analytics_id": str(uuid4())})
            self.assertEqual(chat.status_code, 200)
            self.assertEqual(chat.json()["answer"], "A test answer")
            report = self.get_report()
            self.assertEqual(report.status_code, 503)
            self.assertNotIn("private connection details", report.text + str(logs.output))
        self.assertFalse(self.path.exists())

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
                "answer": "Here is information about BBL.", "next_question": None, "booking_route": "none", "booking_invitation": None,
                "treatment_topics": [
                    {"treatment_number": 1, "topic": "sessions"},
                    {"treatment_number": 1, "topic": "suitability"},
                    {"treatment_number": 1, "topic": "sessions"},
                    {"treatment_number": 800, "topic": "pricing"},
                ],
            }),
        ))])
        analytics_id, session_id = str(uuid4()), "normal-chat-" + str(uuid4())
        original_message = "How many BBL sessions do I need for redness and sagging skin? My email is sample-visitor@example.com"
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
        self.assertEqual(analytics.report(self.today, self.today, "bbl"), [
            {"question": "How many BBL™ sessions are usually needed?", "questions": 1, "conversations": 1},
            {"question": "Who is BBL™ suitable for?", "questions": 1, "conversations": 1},
        ])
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


@unittest.skipUnless(os.getenv("TEST_DOCUMENTDB_PORT"), "Requires a disposable DocumentDB Local container")
class DocumentDBTests(MultiTopicChecks, unittest.TestCase):
    def setUp(self):
        # Trust the disposable loopback server's self-signed localhost cert only
        # in this test. Keep driver TLS and hostname verification enabled.
        port = int(os.environ["TEST_DOCUMENTDB_PORT"])
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        cert = Path(directory.name) / "localhost.pem"
        cert.write_text(ssl.get_server_certificate(("localhost", port), timeout=5))
        self.enterContext(patch("certifi.where", return_value=str(cert)))
        self.store = DocumentDBAnalytics(
            f"mongodb://analytics:TestLocalOnly739@localhost:{port}/?tls=true&authMechanism=SCRAM-SHA-256",
            "analytics_test_" + uuid4().hex,
        )
        self.addCleanup(self.store.close)
        self.enterContext(patch.object(analytics, "document_store", self.store))
        self.addCleanup(self.drop_test_database)
        self.bbl = analytics.Treatment("bbl", "BBL™")
        self.end = analytics.today()
        self.today = self.end

    def drop_test_database(self):
        db = self.store.collection().database
        db.client.drop_database(db.name)

    def test_totals_unique_conversations_reconnect_and_privacy(self):
        yesterday = self.end - timedelta(days=1)
        visitor = uuid4()
        sofwave = analytics.Treatment("sofwave", "Sofwave™")
        analytics.record_turn(visitor, yesterday, ((self.bbl, "pricing"),))
        analytics.record_turn(visitor, self.end, ((self.bbl, "pricing"), (sofwave, "overview")))
        analytics.record_turn(visitor, self.end, ((self.bbl, "recovery"),))
        analytics.record_turn(uuid4(), self.end, ((self.bbl, "pricing"),))
        self.store.close()
        self.assertEqual(analytics.report(yesterday, self.end), [
            {"treatment_key": "bbl", "treatment_name": "BBL™", "questions": 4, "conversations": 2},
            {"treatment_key": "sofwave", "treatment_name": "Sofwave™", "questions": 1, "conversations": 1},
        ])
        self.assertEqual(analytics.report(self.end, self.end)[0]["questions"], 3)
        self.assertEqual(analytics.report(yesterday, self.end, "bbl"), [
            {"question": "How much does BBL™ cost?", "questions": 3, "conversations": 2},
            {"question": "What is recovery like after BBL™?", "questions": 1, "conversations": 1},
        ])
        for doc in self.store.collection().find():
            self.assertEqual(set(doc), {
                "_id", "day", "treatment_key", "treatment_name", "topic",
                "conversation_key", "question_count", "expires_at",
            })
            self.assertNotIn(str(visitor), str(doc))
            self.assertNotIn(visitor.hex, str(doc))

    def test_concurrent_counter_and_vancouver_retention(self):
        visitor = uuid4()
        first = analytics.first_retained_day(self.end)
        expired = first - timedelta(days=1)
        analytics.record_turn(visitor, expired, ((self.bbl, "overview"),))
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(analytics.record_turn, visitor, first, ((self.bbl, "overview"),))
                       for _ in range(20)]
            for future in futures:
                future.result()
        collection = self.store.collection()
        self.assertEqual(collection.count_documents({}), 1)
        row = collection.find_one()
        self.assertEqual(row["question_count"], 20)
        expected = datetime.combine(self.end + timedelta(days=1), datetime.min.time(), analytics.VANCOUVER)
        self.assertEqual(row["expires_at"].replace(tzinfo=timezone.utc), expected)
        self.assertEqual(collection.index_information()["expires_at_1"]["expireAfterSeconds"], 0)
        collection.insert_one({"day": expired.isoformat()})
        analytics.purge_existing_database(self.end)
        self.assertEqual(collection.count_documents({}), 1)
        self.assertEqual(collection.find_one()["day"], first.isoformat())


if __name__ == "__main__":
    unittest.main()
