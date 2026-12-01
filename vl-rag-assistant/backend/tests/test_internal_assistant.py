import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from qdrant_client import QdrantClient, models

from app.admin import knowledge as public_admin
from app.internal import router as internal
from app.knowledge import index
from app.main import app
from app.services import knowledge_service as knowledge, rag_service, vector_store


class TestEncoding:
    @staticmethod
    def encode_ordinary(text):
        return text.split()


class InternalAssistantTests(unittest.TestCase):
    def setUp(self):
        self.store = QdrantClient(":memory:")
        self.addCleanup(self.store.close)
        self.vector = [1.0] + [0.0] * (knowledge.DIMENSIONS - 1)
        for name in ("public-test", "staff-test"):
            self.store.create_collection(name, vectors_config=models.VectorParams(
                size=knowledge.DIMENSIONS, distance=models.Distance.COSINE,
            ))
        for module in (knowledge, vector_store, index, internal):
            self.patch(module, "QDRANT_COLLECTION_NAME", "public-test")
        for module in (internal, rag_service):
            self.patch(module, "INTERNAL_QDRANT_COLLECTION_NAME", "staff-test")
        for module in (internal, public_admin, vector_store):
            self.patch(module, "get_qdrant_client", return_value=self.store)
        for module in (internal, public_admin):
            self.patch(module, "KNOWLEDGE_ADMIN_TOKEN", "public-admin")
        self.patch(internal, "INTERNAL_STAFF_TOKEN", "staff-reader")
        self.patch(internal, "INTERNAL_KNOWLEDGE_ADMIN_TOKEN", "staff-admin")
        self.patch(knowledge, "embed", side_effect=lambda chunks: [self.vector for _ in chunks])
        self.patch(knowledge, "load_page_link_index")
        self.encoding = patch("app.knowledge.chunking.tiktoken.get_encoding", return_value=TestEncoding()).start()
        self.addCleanup(patch.stopall)
        self.http = TestClient(app)
        self.addCleanup(self.http.close)
        self.admin_headers = {"Authorization": "Bearer staff-admin"}
        self.staff_headers = {"Authorization": "Bearer staff-reader"}
        self.public_headers = {"Authorization": "Bearer public-admin"}
        self.public_key = str(uuid4())
        self.store.upsert("public-test", [models.PointStruct(
            id=self.public_key, vector=self.vector,
            payload={"doc_id": "public-page", "wp_id": 42, "chunk_id": "public-0", "chunk_index": 0,
                     "status": "publish", "title": "Public services", "url": "https://www.vancouverlaser.com/services/",
                     "text": "Public service information"},
        )])

    def patch(self, module, name, *args, **kwargs):
        return patch.object(module, name, *args, **kwargs).start()

    def upload(self, text="STAFF-ONLY-4827", key=None, headers=None):
        return self.http.post(
            internal.ADMIN + "/files" + (f"?key={key}" if key else ""),
            headers={**(headers or self.admin_headers), "X-Knowledge-Filename": "staff-policy.txt"},
            content=text.encode(),
        )

    def sources(self):
        response = self.http.get(internal.ADMIN + "/sources", headers=self.admin_headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["sources"]

    def staff_key(self):
        return next(row["id"] for row in self.sources() if row["scope"] == "internal")

    def snapshot_public(self):
        points, _ = self.store.scroll("public-test", limit=1000, with_vectors=True)
        return [point.model_dump() for point in points]

    def search(self, internal_only=False):
        kwargs = {"collection_name": "staff-test"} if internal_only else {}
        return vector_store.search_qdrant(self.vector, top_k=20, **kwargs)

    def test_internal_upload_replace_remove_do_not_modify_public_points_or_version(self):
        before = self.snapshot_public()
        public_version = index.knowledge_version(self.store)
        initial = internal.current_internal_knowledge_version()
        self.assertEqual(self.upload().status_code, 200)
        uploaded = internal.current_internal_knowledge_version()
        self.assertNotEqual(initial, uploaded)
        key = self.staff_key()
        self.assertEqual(self.upload("STAFF-REPLACEMENT", key=key).status_code, 200)
        replaced = internal.current_internal_knowledge_version()
        self.assertNotEqual(uploaded, replaced)
        self.assertEqual([hit["chunk"]["text"] for hit in self.search(True)], ["STAFF-REPLACEMENT"])
        self.assertEqual(self.http.delete(internal.ADMIN + f"/sources/{key}", headers=self.admin_headers).status_code, 200)
        self.assertFalse(self.search(True))
        self.assertNotEqual(replaced, internal.current_internal_knowledge_version())
        self.assertEqual(before, self.snapshot_public())
        self.assertEqual(public_version, index.knowledge_version(self.store))
        self.assertEqual([hit["chunk"]["text"] for hit in self.search()], ["Public service information"])

    def test_internal_search_combines_both_libraries_with_one_embedding(self):
        self.assertEqual(self.upload().status_code, 200)
        with patch.object(rag_service, "create_query_embedding", return_value=self.vector) as embed:
            hits = rag_service.search_internal_chunks("staff policy")
        embed.assert_called_once()
        self.assertEqual({hit["chunk"]["knowledge_scope"] for hit in hits}, {"public", "internal"})
        context, sources = rag_service.build_context(hits)
        self.assertIn("STAFF-ONLY-4827", context)
        self.assertIn("Public service information", context)
        self.assertIn("staff-policy.txt", [source["title"] for source in sources])

    def test_internal_admin_lists_public_sources_as_read_only_and_cannot_mutate_them(self):
        [public] = self.sources()
        self.assertTrue(public["read_only"])
        self.assertTrue(public["id"].startswith("public:"))
        records, _ = knowledge.catalog(self.store)
        key = next(iter(records))
        before = self.snapshot_public()
        self.assertEqual(self.http.delete(internal.ADMIN + f"/sources/{key}", headers=self.admin_headers).status_code, 422)
        self.assertEqual(self.http.post(internal.ADMIN + f"/sources/{key}/refresh", headers=self.admin_headers).status_code, 422)
        self.assertEqual(self.upload(key=key).status_code, 422)
        self.assertEqual(self.http.delete(internal.ADMIN + f"/sources/{public['id']}", headers=self.admin_headers).status_code, 422)
        self.assertEqual(before, self.snapshot_public())

    def test_public_admin_cannot_access_internal_record(self):
        self.assertEqual(self.upload().status_code, 200)
        key = self.staff_key()
        response = self.http.get("/admin/knowledge/sources", headers=self.public_headers)
        self.assertNotIn("staff-policy", response.text)
        self.assertEqual(self.http.delete(f"/admin/knowledge/sources/{key}", headers=self.public_headers).status_code, 422)
        self.assertEqual(self.staff_key(), key)

    def test_staff_and_admin_permissions_are_separate(self):
        for path in ("/internal/knowledge/version", internal.ADMIN + "/sources"):
            self.assertEqual(self.http.get(path).status_code, 401)
            self.assertEqual(self.http.get(path, headers=self.public_headers).status_code, 401)
        self.assertEqual(self.http.get("/internal/knowledge/version", headers=self.staff_headers).status_code, 200)
        self.assertEqual(self.http.get("/internal/knowledge/version", headers=self.admin_headers).status_code, 401)
        self.assertEqual(self.upload(headers=self.staff_headers).status_code, 401)
        with patch("app.main.answer_question") as answer:
            self.assertEqual(self.http.post("/internal/chat", json={"message": "secret"}).status_code, 401)
            answer.assert_not_called()

    def test_internal_disabled_or_misconfigured_fails_closed(self):
        with patch.object(internal, "INTERNAL_STAFF_TOKEN", ""):
            self.assertEqual(self.http.get("/internal").status_code, 404)
        with patch.object(internal, "INTERNAL_KNOWLEDGE_ADMIN_TOKEN", ""):
            self.assertEqual(self.http.get(internal.ADMIN).status_code, 404)
        with patch.object(internal, "INTERNAL_QDRANT_COLLECTION_NAME", "public-test"):
            self.assertEqual(self.upload().status_code, 503)
            self.assertEqual(self.http.get("/internal").status_code, 503)
        with patch.object(internal, "INTERNAL_KNOWLEDGE_ADMIN_TOKEN", "public-admin"):
            self.assertEqual(self.upload().status_code, 503)

    def test_public_updates_change_internal_version_and_are_immediately_shared(self):
        before = internal.current_internal_knowledge_version()
        response = self.http.post("/admin/knowledge/files", headers={
            **self.public_headers, "X-Knowledge-Filename": "new-public.txt", "X-Knowledge-Public": "yes",
        }, content=b"New shared fact")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotEqual(before, internal.current_internal_knowledge_version())
        self.assertIn("new-public.txt", [row["title"] for row in self.sources() if row["read_only"]])
        self.assertFalse(knowledge.list_sources(self.store, collection_name="staff-test"))

    def test_failed_publication_keeps_internal_version_and_hides_pending_chunks(self):
        before = internal.current_internal_knowledge_version()
        with patch.object(knowledge, "write_record", side_effect=RuntimeError("failed")), self.assertLogs("app.internal.router", level="ERROR"):
            self.assertEqual(self.upload().status_code, 502)
        self.assertEqual(before, internal.current_internal_knowledge_version())
        self.assertFalse(self.search(True))

    def test_internal_chat_resets_history_after_internal_upload(self):
        version = internal.current_internal_knowledge_version()
        self.assertEqual(self.upload().status_code, 200)
        with patch("app.main.answer_question", return_value={"answer": "Employee answer", "sources": []}) as answer:
            response = self.http.post("/internal/chat", headers=self.staff_headers, json={
                "message": "What changed?", "knowledge_version": version,
                "history": [{"role": "assistant", "content": "Old facts"}],
            })
        self.assertEqual(response.status_code, 200, response.text)
        answer.assert_called_once_with("What changed?", history=[], internal=True)
        self.assertTrue(response.json()["history_reset"])
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_internal_chat_rechecks_updates_during_generation(self):
        with (
            patch("app.main.current_internal_knowledge_version", side_effect=["old", "new", "new"]),
            patch("app.main.answer_question", side_effect=[
                {"answer": "Outdated secret", "sources": []}, {"answer": "Current fact", "sources": []},
            ]) as answer,
        ):
            response = self.http.post("/internal/chat", headers=self.staff_headers, json={
                "message": "Which policy?", "knowledge_version": "old",
                "history": [{"role": "user", "content": "Old"}],
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["answer"], "Current fact")
        self.assertEqual(answer.call_args.kwargs, {"history": [], "internal": True})

    def test_internal_upload_preserves_public_chat_history_and_routing(self):
        version = index.knowledge_version(self.store)
        self.assertEqual(self.upload().status_code, 200)
        history = [{"role": "user", "content": "Public context"}]
        with (
            patch("app.main.current_knowledge_version", side_effect=lambda: index.knowledge_version(self.store)),
            patch("app.main.answer_question", return_value={"answer": "Public answer", "sources": []}) as answer,
        ):
            response = self.http.post("/chat", json={
                "message": "Follow up", "knowledge_version": version, "history": history,
                "internal": True, "collection_name": "staff-test",
            })
        self.assertEqual(response.status_code, 200)
        answer.assert_called_once_with("Follow up", history=history)
        self.assertFalse(response.json()["history_reset"])

    def test_identical_page_ids_and_campaign_expansion_remain_collection_scoped(self):
        payload = {"doc_id": "pages-11-11-event", "wp_id": 42, "title": "11-11 Event", "status": "publish"}
        for collection, marker in (("public-test", "PUBLIC-OFFER"), ("staff-test", "PRIVATE-OFFER")):
            self.store.upsert(collection, [models.PointStruct(
                id=str(uuid4()), vector=self.vector, payload={**payload, "chunk_id": marker, "text": marker},
            )])
        public_hits = self.search()
        internal_hits = self.search(True)
        self.assertNotIn("PRIVATE-OFFER", str(public_hits))
        self.assertNotIn("PUBLIC-OFFER", str(internal_hits))
        self.assertIn("PRIVATE-OFFER", str(internal_hits))

    def test_pages_have_distinct_labels_no_embedded_credentials_and_no_cache(self):
        for path in ("/internal", internal.ADMIN):
            response = self.http.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])
            self.assertNotIn("staff-reader", response.text)
            self.assertNotIn("staff-admin", response.text)
        self.assertIn('data-library="internal"', self.http.get(internal.ADMIN).text)
        self.assertNotIn('data-library="internal"', self.http.get("/admin/knowledge").text)
