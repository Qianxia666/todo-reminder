"""Contract tests for the `/api/*` guard (`app/api_auth.py`).

`tests/test_api.py` covers task and settings behaviour *with* the nonce already
supplied; this module owns the guard itself: who gets in, who gets 401, who gets
403, what the refusal looks like, and what the browser is allowed to hold.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import database
from app.api_auth import AUTH_ENV_VAR, CSRF_COOKIE
from app.main import app

# Not a credential: the value is only ever compared against itself inside this
# module, never used against a real deployment.
EXPECTED_AUTH = "guard-test-value"

# Every route that reaches business state. Kept as data so a newly added
# `/api/*` route that forgets the guard shows up as a gap here, not as silence.
GUARDED_ROUTES = (
    ("GET", "/api/tasks"),
    ("POST", "/api/tasks"),
    ("PUT", "/api/tasks/1"),
    ("DELETE", "/api/tasks/1"),
    ("GET", "/api/settings"),
    ("POST", "/api/settings"),
    ("POST", "/api/settings/test"),
)


class AppTestCase(unittest.TestCase):
    """Fresh SQLite file per test plus a clean `TODO_API_TOKEN`."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        database.DB_PATH = Path(self.temp_dir.name) / "auth.db"
        database.init_db()
        env = patch.dict(os.environ, {AUTH_ENV_VAR: ""})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def make_client(self, base_url: str = "http://testserver") -> TestClient:
        client = TestClient(app, base_url=base_url)
        self.addCleanup(client.close)
        return client

    def primed_client(self, base_url: str = "http://testserver") -> TestClient:
        """A client that already holds the nonce and echoes it on every call."""
        client = self.make_client(base_url)
        page = client.get("/")
        self.assertEqual(page.status_code, 200, page.text)
        client.headers["x-csrf-token"] = client.cookies[CSRF_COOKIE]
        return client


class LocalModeAuthTests(AppTestCase):
    def test_malformed_origin_is_rejected_with_403_not_500(self) -> None:
        # urlsplit("http://[") 抛 ValueError；守卫必须 fail-closed 返回 403，
        # 不能把未鉴权请求变成 500（还会打异常栈）。
        client = self.primed_client()
        response = client.post(
            "/api/tasks",
            json={},
            headers={"Origin": "http://["},
        )
        self.assertEqual(response.status_code, 403, response.text)

    def test_pages_are_readable_anonymously_and_issue_the_nonce(self) -> None:
        client = self.make_client()
        first = client.get("/")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(client.get("/tasks").status_code, 200)
        cookie = first.headers.get("set-cookie", "")
        self.assertIn(f"{CSRF_COOKIE}=", cookie)
        self.assertIn("Path=/", cookie)
        self.assertIn("SameSite=Strict", cookie)
        # The frontend has to read the value back, so HttpOnly would break the
        # design; it is a nonce, not a credential bearer.
        self.assertNotIn("HttpOnly", cookie)
        self.assertNotIn("Secure", cookie)  # this client runs over plain http

    def test_nonce_is_secure_when_the_request_is_https(self) -> None:
        client = self.make_client("https://testserver")
        cookie = client.get("/").headers.get("set-cookie", "")
        self.assertIn("Secure", cookie)
        self.assertIn("SameSite=Strict", cookie)

    def test_nonce_is_not_reissued_when_already_present(self) -> None:
        client = self.make_client()
        first = client.get("/").headers.get("set-cookie", "")
        self.assertIn(CSRF_COOKIE, first)
        second = client.get("/").headers.get("set-cookie")
        self.assertIsNone(second, "cookie should be handed out once per browser")

    def test_static_assets_stay_anonymous_and_set_no_cookies(self) -> None:
        client = self.make_client()
        response = client.get("/static/app.js")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("set-cookie", response.headers)

    def test_missing_pages_get_no_csrf_cookie(self) -> None:
        client = self.make_client()
        response = client.get("/missing-page")
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("set-cookie", response.headers)

    def test_cookie_alone_is_not_enough_for_any_api_route(self) -> None:
        client = self.make_client()
        client.get("/")  # hold the nonce, but never echo it
        self.assertIn(CSRF_COOKIE, client.cookies)
        for method, path in GUARDED_ROUTES:
            with self.subTest(method=method, path=path):
                response = client.request(method, path, json={})
                self.assertEqual(response.status_code, 401, response.text)
                self.assertIn("csrf", response.json()["detail"])

    def test_mismatched_nonce_is_rejected(self) -> None:
        client = self.primed_client()
        client.headers["x-csrf-token"] = "not-the-nonce"
        response = client.get("/api/tasks")
        self.assertEqual(response.status_code, 403, response.text)

    def test_matching_nonce_is_accepted(self) -> None:
        client = self.primed_client()
        self.assertEqual(client.get("/api/tasks").status_code, 200)
        self.assertEqual(client.get("/api/settings").status_code, 200)

    def test_cross_origin_requests_are_rejected_even_with_a_valid_nonce(self) -> None:
        client = self.primed_client()
        response = client.get("/api/tasks", headers={"origin": "https://untrusted.example"})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertNotIn("access-control-allow-origin", response.headers)

    def test_opaque_origin_is_rejected(self) -> None:
        client = self.primed_client()
        response = client.get("/api/tasks", headers={"origin": "null"})
        self.assertEqual(response.status_code, 403, response.text)

    def test_same_origin_and_loopback_origins_are_accepted(self) -> None:
        client = self.primed_client()
        for origin in ("http://testserver", "http://127.0.0.1:8000", "http://localhost:5173"):
            with self.subTest(origin=origin):
                response = client.get("/api/tasks", headers={"origin": origin})
                self.assertEqual(response.status_code, 200, response.text)

    def test_configured_origins_survive_a_host_rewrite_and_forwarded_host_is_ignored(
        self,
    ) -> None:
        env = patch.dict(os.environ, {"TODO_ALLOWED_ORIGINS": ""})
        env.start()
        self.addCleanup(env.stop)

        # 反代把 Host 改写成上游地址后，外部域名既不等于 Host 也不是回环
        client = self.primed_client("http://upstream.internal:8000")
        external = {"origin": "https://todo.example.com"}
        self.assertEqual(client.get("/api/tasks", headers=external).status_code, 403)

        with patch.dict(os.environ, {"TODO_ALLOWED_ORIGINS": "https://todo.example.com"}):
            self.assertEqual(client.get("/api/tasks", headers=external).status_code, 200)
            wrong_scheme = {"origin": "http://todo.example.com"}
            self.assertEqual(client.get("/api/tasks", headers=wrong_scheme).status_code, 403)

        with patch.dict(os.environ, {"TODO_ALLOWED_ORIGINS": "todo.example.com"}):
            self.assertEqual(client.get("/api/tasks", headers=external).status_code, 200)

    def test_forged_forwarded_host_cannot_self_certify_an_origin(self) -> None:
        # X-Forwarded-Host 由调用方提供：若能拿它替代 Host，任何攻击者都能让
        # Origin 与"自己的 XFH"相等，从而自证同源、绕过整层校验。
        env = patch.dict(os.environ, {"TODO_ALLOWED_ORIGINS": "", "TODO_TRUST_PROXY": "1"})
        env.start()
        self.addCleanup(env.stop)
        client = self.primed_client("http://upstream.internal:8000")

        for origin in ("https://evil.example", "https://todo.example.com"):
            with self.subTest(origin=origin):
                response = client.get(
                    "/api/tasks",
                    headers={
                        "origin": origin,
                        "x-forwarded-host": origin.split("://", 1)[1],
                    },
                )
                self.assertEqual(response.status_code, 403, response.text)

    def test_refusals_still_carry_the_security_headers(self) -> None:
        client = self.make_client()
        client.get("/")
        response = client.get("/api/tasks")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertIn("default-src 'self'", response.headers["content-security-policy"])
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")


class TokenModeAuthTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        env = patch.dict(os.environ, {AUTH_ENV_VAR: EXPECTED_AUTH})
        env.start()
        self.addCleanup(env.stop)

    def test_pages_stay_anonymous_in_token_mode(self) -> None:
        client = self.make_client()
        self.assertEqual(client.get("/").status_code, 200)
        self.assertEqual(client.get("/static/app.js").status_code, 200)

    def test_missing_credentials_are_401_with_a_challenge(self) -> None:
        client = self.make_client()
        response = client.get("/api/tasks")
        self.assertEqual(response.status_code, 401, response.text)
        self.assertEqual(response.headers["www-authenticate"], "Bearer")

    def test_wrong_credentials_are_403(self) -> None:
        client = self.make_client()
        for headers in (
            {"authorization": "Bearer wrong-value"},
            {"x-api-token": "wrong-value"},
        ):
            with self.subTest(headers=sorted(headers)):
                response = client.get("/api/tasks", headers=headers)
                self.assertEqual(response.status_code, 403, response.text)

    def test_unknown_scheme_gets_a_challenge_not_a_verdict(self) -> None:
        # RFC 7235: a scheme the guard does not implement means "no credentials
        # presented for the Bearer scheme", so it is a 401 challenge, never a
        # 403 (which would tell the caller their secret was wrong).
        client = self.make_client()
        response = client.get("/api/tasks", headers={"authorization": f"Basic {EXPECTED_AUTH}"})
        self.assertEqual(response.status_code, 401, response.text)
        self.assertEqual(response.headers["www-authenticate"], "Bearer")

    def test_bearer_and_custom_header_are_both_accepted(self) -> None:
        client = self.make_client()
        for headers in (
            {"authorization": f"Bearer {EXPECTED_AUTH}"},
            {"x-api-token": EXPECTED_AUTH},
        ):
            with self.subTest(headers=sorted(headers)):
                response = client.get("/api/tasks", headers=headers)
                self.assertEqual(response.status_code, 200, response.text)

    def test_csrf_nonce_does_not_substitute_for_the_token(self) -> None:
        client = self.primed_client()
        response = client.get("/api/tasks")
        self.assertEqual(response.status_code, 401, response.text)

    def test_token_mode_still_rejects_cross_origin_callers(self) -> None:
        client = self.make_client()
        response = client.get(
            "/api/tasks",
            headers={
                "authorization": f"Bearer {EXPECTED_AUTH}",
                "origin": "https://untrusted.example",
            },
        )
        self.assertEqual(response.status_code, 403, response.text)


if __name__ == "__main__":
    unittest.main()
