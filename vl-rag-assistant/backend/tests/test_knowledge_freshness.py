import unittest
from unittest.mock import call, patch

from fastapi.testclient import TestClient

from app.main import app


class KnowledgeFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.http = TestClient(app)
        self.addCleanup(self.http.close)
        self.history = [
            {"role": "user", "content": "What is the Aurora welcome code?"},
            {"role": "assistant", "content": "MAPLE-4827"},
        ]
        self.payload = {
            "message": "When is the Aurora Demo Evening?",
            "session_id": self.id(),
            "history": self.history,
            "knowledge_version": "old",
        }
        self.version = patch("app.main.current_knowledge_version", return_value="new").start()
        self.answer = patch("app.main.answer_question", return_value={
            "answer": "I do not have enough information.", "sources": [],
        }).start()
        self.limiter = patch("app.main.chat_rate_limiter.enabled", False).start()
        self.addCleanup(patch.stopall)

    def test_changed_knowledge_discards_old_history_before_model_call(self):
        response = self.http.post("/chat", json=self.payload)
        self.assertEqual(response.status_code, 200)
        self.answer.assert_called_once_with(self.payload["message"], history=[])
        self.assertEqual(response.json()["knowledge_version"], "new")
        self.assertTrue(response.json()["history_reset"])

    def test_unchanged_knowledge_preserves_follow_up_context(self):
        self.payload["knowledge_version"] = "new"
        response = self.http.post("/chat", json=self.payload)
        self.assertEqual(response.status_code, 200)
        self.answer.assert_called_once_with(self.payload["message"], history=self.history)
        self.assertFalse(response.json()["history_reset"])

    def test_unversioned_browser_history_is_not_reused(self):
        self.payload.pop("knowledge_version")
        response = self.http.post("/chat", json=self.payload)
        self.assertEqual(response.status_code, 200)
        self.answer.assert_called_once_with(self.payload["message"], history=[])

    def test_update_during_generation_retries_without_expired_history(self):
        self.payload["knowledge_version"] = "old"
        self.version.side_effect = ["old", "new", "new"]
        self.answer.side_effect = [
            {"answer": "Expired event details", "sources": []},
            {"answer": "I do not have enough information.", "sources": []},
        ]
        response = self.http.post("/chat", json=self.payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.answer.call_args_list, [
            call(self.payload["message"], history=self.history),
            call(self.payload["message"], history=[]),
        ])
        self.assertNotIn("Expired", response.json()["answer"])
        self.assertTrue(response.json()["history_reset"])

    def test_repeated_updates_do_not_return_a_stale_answer(self):
        self.version.side_effect = ["old", "new", "newer"]
        response = self.http.post("/chat", json=self.payload)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("answer", response.json())

    def test_version_endpoint_is_not_cached_and_does_not_generate_answers(self):
        response = self.http.get("/knowledge/version")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.json(), {"knowledge_version": "new"})
        self.answer.assert_not_called()

    def test_failed_version_read_does_not_fall_back_to_old_history(self):
        self.version.side_effect = RuntimeError("store unavailable")
        with self.assertLogs("app.main", level="ERROR"):
            response = self.http.post("/chat", json=self.payload)
        self.assertEqual(response.status_code, 500)
        self.answer.assert_not_called()
