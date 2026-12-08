import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app import staff_auth
from app.internal import router as internal
from app.services import follow_up_service as follow_ups


class StaffSessionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for replacement in (
            patch.dict(os.environ, {"INQUIRY_NOTIFICATION_TO": ""}),
            patch.object(follow_ups, "FOLLOW_UP_DB_PATH", Path(directory.name) / "staff.sqlite3"),
            patch.dict(os.environ, {"STAFF_PORTAL_PASSWORD": "workspace-test-password"}),
            patch("app.admin.knowledge.KNOWLEDGE_ADMIN_TOKEN", "public-admin"),
            patch.object(internal, "KNOWLEDGE_ADMIN_TOKEN", "public-admin"),
            patch.object(internal, "INTERNAL_STAFF_TOKEN", "staff-token"),
            patch.object(internal, "INTERNAL_KNOWLEDGE_ADMIN_TOKEN", "internal-admin"),
            patch.object(internal, "INTERNAL_QDRANT_COLLECTION_NAME", "separate-staff-collection"),
            patch.object(internal, "current_internal_knowledge_version", return_value="test-version"),
            patch("app.portal.note_tracker_count", return_value={"count": 3, "state": "ready"}),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)
        staff_auth.login_limiter.clear()
        self.http = TestClient(app)
        self.addCleanup(self.http.close)

    def login(self, client=None, **fields):
        return (client or self.http).post("/apps/login", data={
            "username": "staff", "password": "workspace-test-password", "next": "/apps", **fields,
        }, follow_redirects=False)

    def test_native_login_form_supports_browser_password_managers(self):
        page = self.http.get("/apps")
        self.assertEqual(page.status_code, 200)
        self.assertIn('method="post" action="/apps/login"', page.text)
        self.assertIn('name="password" autocomplete="current-password"', page.text)
        self.assertIn('autocomplete="username"', page.text)
        self.assertNotIn('href="/admin/inquiries"', page.text)
        self.assertNotIn("workspace-test-password", page.text)
        # Native same-origin POSTs need an Origin header; no-referrer can turn
        # it into "null" in Chrome and incorrectly block a valid form login.
        self.assertEqual(page.headers["Referrer-Policy"], "same-origin")

    def test_one_login_opens_home_inquiries_and_internal_without_bearer_tokens(self):
        self.assertEqual(self.login().status_code, 303)
        for path in ("/apps", "/admin/inquiries", "/internal"):
            response = self.http.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn('type="password"', response.text)
            self.assertNotIn("workspace-test-password", response.text)
        self.assertEqual(self.http.get("/apps/summary").json()["website_inquiries"]["count"], 0)
        self.assertEqual(self.http.get("/admin/inquiries/items").status_code, 200)
        self.assertEqual(self.http.get("/internal/knowledge/version").json(), {"knowledge_version": "test-version"})
        # Shared access remains separate from knowledge editing privileges.
        self.assertEqual(self.http.get("/admin/knowledge/sources").status_code, 401)
        self.assertEqual(self.http.get("/admin/internal/knowledge/sources").status_code, 401)
        with patch("app.admin.knowledge.KNOWLEDGE_ADMIN_TOKEN", ""):
            self.assertEqual(self.http.get("/admin/inquiries/items").status_code, 200)
            self.assertEqual(self.http.get("/admin/knowledge/sources").status_code, 404)

    def test_cookie_is_persistent_http_only_and_lasts_exactly_twenty_hours(self):
        response = self.login()
        cookie = response.headers["set-cookie"]
        self.assertIn("Max-Age=72000", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=lax", cookie)
        self.assertIn("expires=", cookie)
        self.assertIn("Path=/", cookie)
        self.assertNotIn("Domain=", cookie)
        self.assertNotIn("workspace-test-password", cookie)
        # Only a hash of the session credential is stored on disk.
        with staff_auth.connect() as connection:
            record = connection.execute("SELECT * FROM staff_sessions").fetchone()
        self.assertNotEqual(record["token_hash"], self.http.cookies.get(staff_auth.COOKIE_NAME))
        self.assertEqual(len(record["token_hash"]), 64)

    def test_workspace_password_alone_opens_inquiries_and_updates_counts(self):
        from app.schemas import FollowUpRequest
        with patch("app.admin.knowledge.KNOWLEDGE_ADMIN_TOKEN", ""), \
             patch.object(staff_auth.config, "KNOWLEDGE_ADMIN_TOKEN", ""), \
             patch.object(internal, "KNOWLEDGE_ADMIN_TOKEN", ""):
            self.assertEqual(self.login().status_code, 303)
            self.assertEqual(self.http.get("/admin/inquiries").status_code, 200)
            follow_ups.save_follow_up(FollowUpRequest(
                session_id="password-only-inquiry", name="Synthetic Visitor", email="test@example.test", consent=True,
            ))
            self.assertEqual(self.http.get("/admin/inquiries/items").status_code, 200)
            self.assertEqual(self.http.get("/apps/summary").json()["website_inquiries"]["count"], 1)
            moved = self.http.patch("/admin/inquiries/status", json={
                "session_id": "password-only-inquiry", "status": "done", "expected_version": 0,
            }, headers={"X-Staff-Request": "1"})
            self.assertEqual(moved.status_code, 200)
            self.assertEqual(self.http.get("/apps/summary").json()["website_inquiries"]["count"], 0)
            self.assertEqual(self.http.get("/internal/knowledge/version").status_code, 200)
            self.assertEqual(self.http.get("/admin/knowledge/sources").status_code, 404)
            self.assertEqual(self.http.get("/admin/internal/knowledge/sources").status_code, 401)
            with TestClient(app) as guest:
                self.assertEqual(guest.get("/admin/inquiries", follow_redirects=False).status_code, 303)
                self.assertEqual(guest.get("/admin/inquiries/items").status_code, 401)
                self.assertEqual(guest.get("/apps/summary").status_code, 401)

    def test_shared_session_opens_internal_chat_without_legacy_staff_token(self):
        with patch.object(internal, "INTERNAL_STAFF_TOKEN", ""), \
             patch.object(internal, "KNOWLEDGE_ADMIN_TOKEN", ""), \
             patch("app.admin.knowledge.KNOWLEDGE_ADMIN_TOKEN", ""), \
             patch.object(staff_auth.config, "KNOWLEDGE_ADMIN_TOKEN", ""):
            self.assertEqual(self.http.get("/internal", follow_redirects=False).status_code, 303)
            self.assertEqual(self.http.get("/internal/knowledge/version").status_code, 401)
            self.assertEqual(self.login().status_code, 303)
            self.assertEqual(self.http.get("/internal").status_code, 200)
            self.assertEqual(self.http.get("/internal/knowledge/version").status_code, 200)
            with patch("app.main.current_internal_knowledge_version", return_value="test-version"), \
                 patch("app.main.answer_question", return_value={"answer": "Private test answer", "sources": []}) as answer:
                response = self.http.post("/internal/chat", json={"message": "Synthetic question"}, headers={"X-Staff-Request": "1"})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(answer.call_args.kwargs["internal"])
            self.assertEqual(self.http.get("/internal/knowledge/version", headers={"Authorization": "Bearer old-staff-token"}).status_code, 404)
            self.assertEqual(self.http.get("/admin/internal/knowledge/sources").status_code, 401)
            with patch.object(internal, "INTERNAL_QDRANT_COLLECTION_NAME", ""):
                self.assertEqual(self.http.get("/internal").status_code, 404)
                self.assertEqual(self.http.get("/internal/knowledge/version").status_code, 404)
            with patch.object(internal, "INTERNAL_QDRANT_COLLECTION_NAME", internal.QDRANT_COLLECTION_NAME):
                self.assertEqual(self.http.get("/internal").status_code, 503)

    def test_session_survives_a_new_browser_client_without_extending_expiry(self):
        with patch.object(staff_auth.time, "time", return_value=100000):
            self.login()
        cookies = dict(self.http.cookies)
        with TestClient(app, cookies=cookies) as reopened:
            with patch.object(staff_auth.time, "time", return_value=171999):
                response = reopened.get("/apps/summary")
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("set-cookie", response.headers)
            with patch.object(staff_auth.time, "time", return_value=172000):
                self.assertEqual(reopened.get("/apps/summary").status_code, 401)
                self.assertIn("Welcome to your workspace", reopened.get("/apps").text)
                self.assertEqual(reopened.get("/internal", follow_redirects=False).status_code, 303)

    def test_wrong_password_never_creates_a_session_or_echoes_input(self):
        response = self.login(password="wrong-private-password")
        self.assertEqual(response.status_code, 401)
        self.assertIn("Incorrect password", response.text)
        self.assertNotIn("wrong-private-password", response.text)
        self.assertNotIn("set-cookie", response.headers)
        self.assertEqual(self.http.get("/apps/session").status_code, 401)

    def test_direct_app_visits_return_to_original_app_after_login(self):
        for path in ("/internal", "/admin/inquiries"):
            with self.subTest(path=path):
                self.http.cookies.clear()
                redirect = self.http.get(path, follow_redirects=False)
                self.assertEqual(redirect.status_code, 303)
                login_page = self.http.get(redirect.headers["location"])
                self.assertIn(f'name="next" value="{path}"', login_page.text)
                self.assertEqual(self.login(next=path).headers["location"], path)
        self.assertEqual(self.login(next="https://evil.example/").headers["location"], "/apps")

    def test_logout_revokes_session_across_tabs_even_if_cookie_is_replayed(self):
        self.login()
        old_cookies = dict(self.http.cookies)
        response = self.http.post("/apps/logout", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertIn("Max-Age=0", response.headers["set-cookie"])
        with TestClient(app, cookies=old_cookies) as other_tab:
            for path in ("/apps/session", "/apps/summary", "/admin/inquiries/items", "/internal/knowledge/version"):
                self.assertEqual(other_tab.get(path).status_code, 401)

    def test_password_rotation_and_cookie_tampering_invalidate_sessions(self):
        self.login()
        with patch.dict(os.environ, {"STAFF_PORTAL_PASSWORD": "rotated-password"}):
            self.assertEqual(self.http.get("/apps/session").status_code, 401)
        self.http.cookies.clear()
        self.http.cookies.set(staff_auth.COOKIE_NAME, "x" * 43)
        self.assertEqual(self.http.get("/apps/session").status_code, 401)

    def test_cookie_mutations_require_same_origin_staff_request(self):
        self.login()
        payload = {"session_id": "missing", "status": "done", "expected_version": 0}
        self.assertEqual(self.http.patch("/admin/inquiries/status", json=payload).status_code, 403)
        self.assertEqual(self.http.patch("/admin/inquiries/status", json=payload, headers={
            "X-Staff-Request": "1", "Origin": "https://other.example",
        }).status_code, 403)
        self.assertEqual(self.http.patch("/admin/inquiries/status", json=payload, headers={
            "X-Staff-Request": "1", "Origin": "http://testserver",
        }).status_code, 404)
        self.assertEqual(self.http.post("/apps/logout", headers={"Origin": "https://other.example"}).status_code, 403)
        self.assertEqual(self.http.get("/apps/session").status_code, 200)
        self.assertEqual(self.http.post("/apps/login", data={"password": "workspace-test-password"}, headers={
            "Sec-Fetch-Site": "cross-site",
        }).status_code, 403)

    def test_cookie_allows_real_board_moves_and_internal_chat(self):
        from app.schemas import FollowUpRequest
        self.login()
        follow_ups.save_follow_up(FollowUpRequest(
            session_id="cookie-inquiry", name="Synthetic Visitor", email="test@example.test", consent=True,
        ))
        moved = self.http.patch("/admin/inquiries/status", json={
            "session_id": "cookie-inquiry", "status": "done", "expected_version": 0,
        }, headers={"X-Staff-Request": "1"})
        self.assertEqual(moved.status_code, 200)
        self.assertEqual(moved.json()["item"]["status"], "done")
        with patch("app.main.current_internal_knowledge_version", return_value="test-version"), \
             patch("app.main.answer_question", return_value={"answer": "Test answer", "sources": [], "links": []}) as answer:
            response = self.http.post("/internal/chat", json={"message": "Synthetic question"}, headers={"X-Staff-Request": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["answer"], "Test answer")
        self.assertTrue(answer.call_args.kwargs["internal"])

    def test_https_and_production_sessions_always_use_secure_cookie(self):
        with TestClient(app, base_url="https://testserver") as secure:
            self.assertIn("Secure", self.login(client=secure).headers["set-cookie"])
        with patch.object(staff_auth.config, "IS_PRODUCTION", True):
            self.assertIn("Secure", self.login().headers["set-cookie"])

    def test_production_tls_ingress_accepts_https_origin_over_internal_http(self):
        async def tls_ingress(scope, receive, send):
            # Azure terminates TLS before forwarding HTTP to Uvicorn. Browser
            # URLs and Origin are HTTPS, while ASGI may still see scheme=http.
            if scope["type"] == "http":
                scope = {**scope, "scheme": "http"}
            await app(scope, receive, send)

        with patch.object(staff_auth.config, "IS_PRODUCTION", True), \
             TestClient(tls_ingress, base_url="https://clinic.example") as browser:
            browser.headers["Origin"] = "https://clinic.example"
            browser.headers["Sec-Fetch-Site"] = "same-origin"
            response = self.login(client=browser)
            self.assertEqual(response.status_code, 303)
            self.assertIn("Secure", response.headers["set-cookie"])
            self.assertEqual(browser.get("/apps/session").status_code, 200)
            for rejected_origin in ("http://clinic.example", "https://other.example", "null", "https://clinic.example:444"):
                with self.subTest(origin=rejected_origin):
                    blocked = browser.post("/apps/logout", headers={
                        "Origin": rejected_origin, "X-Forwarded-Host": rejected_origin,
                        "X-Forwarded-Proto": "http",
                    }, follow_redirects=False)
                    self.assertEqual(blocked.status_code, 403)
            self.assertEqual(browser.get("/apps/session").status_code, 200)
            change = browser.patch("/admin/inquiries/status", json={
                "session_id": "missing", "status": "done", "expected_version": 0,
            }, headers={"X-Staff-Request": "1"})
            self.assertEqual(change.status_code, 404)  # Authenticated, missing item.
            self.assertEqual(browser.post("/apps/logout", follow_redirects=False).status_code, 303)
            self.assertEqual(browser.get("/apps/session").status_code, 401)

    def test_development_keeps_its_exact_http_origin_and_port(self):
        with patch.object(staff_auth.config, "IS_PRODUCTION", False), \
             TestClient(app, base_url="http://localhost:8027") as browser:
            browser.headers["Origin"] = "http://localhost:8027"
            self.assertEqual(self.login(client=browser).status_code, 303)
            for origin in ("https://localhost:8027", "http://localhost:8028"):
                response = browser.post("/apps/logout", headers={"Origin": origin}, follow_redirects=False)
                self.assertEqual(response.status_code, 403)
            self.assertEqual(browser.post("/apps/logout", follow_redirects=False).status_code, 303)

    def test_login_attempts_are_limited_and_report_retry_after(self):
        for _ in range(10):
            self.assertEqual(self.login(password="wrong").status_code, 401)
        response = self.login()
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response.headers["Retry-After"]), 0)

    def test_unconfigured_or_unavailable_storage_never_reports_a_login_success(self):
        with patch.object(staff_auth, "workspace_password", return_value=""):
            self.assertEqual(self.login().status_code, 503)
        with patch.object(staff_auth, "connect", side_effect=OSError("private details")):
            response = self.login()
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("private details", response.text)
            self.assertNotIn("set-cookie", response.headers)


if __name__ == "__main__":
    unittest.main()
