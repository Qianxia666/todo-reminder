from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from fastapi.testclient import TestClient

from app import database
from app.main import app
from app.reminder import WebhookDelivery

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# Directives the site-wide policy must keep. Asserted as whole directives (not
# substrings) so `script-src 'self'` cannot silently degrade to
# `script-src 'self' 'unsafe-inline'` and still match.
CSP_REQUIRED_DIRECTIVES = (
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self'",
    "img-src 'self' data:",
    "connect-src 'self'",
    "object-src 'none'",
    "frame-ancestors 'none'",
    "base-uri 'none'",
    "form-action 'self'",
)


class TaskApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        database.DB_PATH = Path(self.temp_dir.name) / "api.db"
        database.init_db()
        # Pin "local mode" regardless of what the developer's shell exports, so a
        # stray TODO_API_TOKEN cannot turn every assertion below into a 401.
        env = patch.dict(os.environ, {"TODO_API_TOKEN": ""})
        env.start()
        self.addCleanup(env.stop)
        self.client = TestClient(app)
        # Anonymous pages stay readable (they are just HTML shells), then the
        # shell hands out the double-submit nonce every /api/* call has to echo.
        # The guard's own contract lives in tests/test_api_auth.py.
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200, page.text)
        self.client.headers["x-csrf-token"] = self.client.cookies["todo_csrf"]

    def tearDown(self) -> None:
        self.client.close()
        self.temp_dir.cleanup()

    def _create_task(self, **overrides: object) -> dict[str, object]:
        payload: dict[str, object] = {
            "title": " Review release ",
            "description": " Verify the checklist ",
            "start_at": "2026-07-19T10:30:45",
            "start_all_day": False,
            "end_at": "2026-07-19T11:30:59",
            "end_all_day": False,
            "daily_reminder": True,
        }
        payload.update(overrides)
        response = self.client.post("/api/tasks", json=payload)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_crud_and_partial_update(self) -> None:
        task = self._create_task()
        self.assertEqual(task["title"], "Review release")
        self.assertEqual(task["description"], "Verify the checklist")
        self.assertEqual(task["start_at"], "2026-07-19T10:30:00+08:00")
        self.assertEqual(task["end_at"], "2026-07-19T11:30:00+08:00")

        task_id = int(task["id"])
        response = self.client.put(
            f"/api/tasks/{task_id}", json={"description": None, "end_at": None}
        )
        self.assertEqual(response.status_code, 200, response.text)
        updated = response.json()
        self.assertIsNone(updated["description"])
        self.assertIsNone(updated["end_at"])
        self.assertFalse(updated["end_all_day"])

        self.assertEqual(self.client.delete(f"/api/tasks/{task_id}").status_code, 204)
        self.assertEqual(self.client.get("/api/tasks").json(), [])

    def test_all_day_values_are_normalized_to_beijing_day_bounds(self) -> None:
        task = self._create_task(
            start_at="2026-08-01",
            start_all_day=True,
            end_at="2026-08-03",
            end_all_day=True,
        )
        self.assertEqual(task["start_at"], "2026-08-01T00:00:00+08:00")
        self.assertEqual(task["end_at"], "2026-08-03T23:59:00+08:00")

        same_day = self._create_task(
            start_at="2026-08-05T23:00:00",
            start_all_day=True,
            end_at="2026-08-05T01:00:00",
            end_all_day=True,
        )
        self.assertEqual(same_day["start_at"], "2026-08-05T00:00:00+08:00")
        self.assertEqual(same_day["end_at"], "2026-08-05T23:59:00+08:00")

        response = self.client.put(
            f"/api/tasks/{same_day['id']}",
            json={"start_at": "2026-08-06T23:00:00", "end_at": "2026-08-06T01:00:00"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["start_at"], "2026-08-06T00:00:00+08:00")
        self.assertEqual(response.json()["end_at"], "2026-08-06T23:59:00+08:00")

    def test_schedule_changes_reset_only_relevant_notification_state(self) -> None:
        task = self._create_task()
        task_id = int(task["id"])
        database.update_task(
            task_id,
            {"start_notified": 1, "end_notified": 1, "last_daily_notified": "2026-07-19"},
        )

        response = self.client.put(f"/api/tasks/{task_id}", json={"title": "Renamed"})
        self.assertEqual(response.status_code, 200, response.text)
        renamed = response.json()
        self.assertTrue(renamed["start_notified"])
        self.assertTrue(renamed["end_notified"])
        self.assertEqual(renamed["last_daily_notified"], "2026-07-19")

        response = self.client.put(f"/api/tasks/{task_id}", json={"start_at": "2026-07-19T10:45"})
        self.assertEqual(response.status_code, 200, response.text)
        rescheduled = response.json()
        self.assertFalse(rescheduled["start_notified"])
        self.assertTrue(rescheduled["end_notified"])
        # 改期不重置 last_daily_notified：每日 claim key 已带日程快照，旧快照
        # 自然失效；这里保留"今天已推送"的事实，避免同一天重复推送。
        self.assertEqual(rescheduled["last_daily_notified"], "2026-07-19")

    def test_legacy_second_precision_does_not_reset_notifications_on_unrelated_update(self) -> None:
        task = database.create_task(
            {
                "title": "Legacy precise task",
                "description": None,
                "start_at": "2026-08-01T09:30:45+08:00",
                "start_all_day": 0,
                "end_at": "2026-08-01T11:00:45+08:00",
                "end_all_day": 0,
                "daily_reminder": 1,
            }
        )
        task_id = int(task["id"])
        database.update_task(
            task_id,
            {"start_notified": 1, "end_notified": 1, "last_daily_notified": "2026-08-01"},
        )

        response = self.client.put(f"/api/tasks/{task_id}", json={"title": "Legacy renamed"})
        self.assertEqual(response.status_code, 200, response.text)
        updated = response.json()
        self.assertEqual(updated["start_at"], "2026-08-01T09:30:00+08:00")
        self.assertEqual(updated["end_at"], "2026-08-01T11:00:00+08:00")
        self.assertTrue(updated["start_notified"])
        self.assertTrue(updated["end_notified"])
        self.assertEqual(updated["last_daily_notified"], "2026-08-01")

    def test_settings_update_requires_webhook_to_avoid_silent_clearing(self) -> None:
        base = {
            "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/keep",
            "deadline_notice_minutes": 45,
            "daily_reminder_time": "08:30",
        }
        self.assertEqual(self.client.post("/api/settings", json=base).status_code, 200)

        partial = self.client.post(
            "/api/settings",
            json={"deadline_notice_minutes": 5, "daily_reminder_time": "07:00"},
        )
        self.assertEqual(partial.status_code, 422)

        settings = self.client.get("/api/settings").json()
        # 明文凭据不出服务端：响应里只有掩码 + 布尔状态，真值留在库里
        self.assertEqual(
            settings["webhook_url"], "https://open.feishu.cn/open-apis/bot/v2/hook/****"
        )
        self.assertTrue(settings["webhook_configured"])
        self.assertEqual(database.get_settings()["webhook_url"], base["webhook_url"])
        self.assertEqual(settings["deadline_notice_minutes"], 45)
        self.assertEqual(settings["daily_reminder_time"], "08:30")

    def test_settings_never_echo_the_webhook_token(self) -> None:
        hook_id = "11112222-3333-4444-5555-666677778888"
        hook = f"https://open.feishu.cn/open-apis/bot/v2/hook/{hook_id}"
        body = {
            "webhook_url": hook,
            "deadline_notice_minutes": 30,
            "daily_reminder_time": "09:00",
        }
        created = self.client.post("/api/settings", json=body)
        self.assertEqual(created.status_code, 200, created.text)
        fetched = self.client.get("/api/settings")
        self.assertEqual(fetched.status_code, 200)
        for response in (created, fetched):
            with self.subTest(phase=response.request.method):
                self.assertNotIn(hook_id, response.text)
                self.assertNotIn(hook_id[:12], response.text)
                payload = response.json()
                self.assertTrue(payload["webhook_configured"])
                self.assertTrue(payload["webhook_url"].endswith("/****8888"))
                self.assertEqual(
                    payload["webhook_url"],
                    "https://open.feishu.cn/open-apis/bot/v2/hook/****8888",
                )

    def test_masked_webhook_is_treated_as_keep_existing(self) -> None:
        hook_id = "11112222-3333-4444-5555-666677778888"
        hook = f"https://open.feishu.cn/open-apis/bot/v2/hook/{hook_id}"
        self.assertEqual(
            self.client.post(
                "/api/settings",
                json={
                    "webhook_url": hook,
                    "deadline_notice_minutes": 30,
                    "daily_reminder_time": "09:00",
                },
            ).status_code,
            200,
        )
        masked = self.client.get("/api/settings").json()["webhook_url"]
        saved = self.client.post(
            "/api/settings",
            json={
                "webhook_url": masked,
                "deadline_notice_minutes": 10,
                "daily_reminder_time": "07:30",
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertNotIn(hook_id, saved.text)
        # 掩码回传不得覆盖真值，也不得把掩码写进库
        self.assertEqual(database.get_settings()["webhook_url"], hook)
        self.assertEqual(saved.json()["deadline_notice_minutes"], 10)
        self.assertEqual(saved.json()["daily_reminder_time"], "07:30")

    def test_clear_webhook_flag_is_the_explicit_way_to_remove_the_url(self) -> None:
        hook_id = "11112222-3333-4444-5555-666677778888"
        body = {
            "webhook_url": f"https://open.feishu.cn/open-apis/bot/v2/hook/{hook_id}",
            "deadline_notice_minutes": 30,
            "daily_reminder_time": "09:00",
        }
        self.assertEqual(self.client.post("/api/settings", json=body).status_code, 200)

        cleared = self.client.post(
            "/api/settings", json={**body, "webhook_url": "", "clear_webhook": True}
        )
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertEqual(cleared.json()["webhook_url"], "")
        self.assertFalse(cleared.json()["webhook_configured"])
        self.assertEqual(database.get_settings()["webhook_url"], "")

    def test_mask_is_only_honoured_when_it_matches_the_stored_url(self) -> None:
        hook_id = "11112222-3333-4444-5555-666677778888"
        body = {
            "webhook_url": f"https://open.feishu.cn/open-apis/bot/v2/hook/{hook_id}",
            "deadline_notice_minutes": 30,
            "daily_reminder_time": "09:00",
        }
        self.assertEqual(self.client.post("/api/settings", json=body).status_code, 200)

        stale_mask = "https://open.feishu.cn/open-apis/bot/v2/hook/****0000"
        response = self.client.post("/api/settings", json={**body, "webhook_url": stale_mask})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(database.get_settings()["webhook_url"], body["webhook_url"])

    def test_mask_ignores_query_string(self) -> None:
        hook = (
            "https://open.feishu.cn/open-apis/bot/v2/hook/"
            "11112222-3333-4444-5555-666677778888?sign=abc"
        )
        body = {
            "webhook_url": hook,
            "deadline_notice_minutes": 30,
            "daily_reminder_time": "09:00",
        }
        created = self.client.post("/api/settings", json=body)
        self.assertEqual(created.status_code, 200, created.text)
        # query 不属于 hook token，不能混进末 4 位
        self.assertEqual(
            created.json()["webhook_url"],
            "https://open.feishu.cn/open-apis/bot/v2/hook/****8888",
        )
        self.assertNotIn("sign=abc", created.text)

        saved = self.client.post(
            "/api/settings", json={**body, "webhook_url": created.json()["webhook_url"]}
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(database.get_settings()["webhook_url"], hook)

    def test_masked_webhook_without_stored_value_is_rejected(self) -> None:
        response = self.client.post(
            "/api/settings",
            json={
                "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/****",
                "deadline_notice_minutes": 30,
                "daily_reminder_time": "09:00",
            },
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(database.get_settings()["webhook_url"], "")

    def test_legacy_masked_webhook_urls_can_be_saved_back(self) -> None:
        # 旧库可能存着 http:// 或缺少 path 的地址：GET 返回的掩码必须能原样回传，
        # 否则整页设置会在 pydantic 阶段被判 422，用户连提前分钟数都改不了。
        legacy_http = "http://open.feishu.cn/open-apis/bot/v2/hook/legacy-hook"
        database.update_settings(legacy_http, 30, "09:00")
        mask = self.client.get("/api/settings").json()["webhook_url"]
        self.assertTrue(mask.startswith("http://open.feishu.cn/"), mask)
        saved = self.client.post(
            "/api/settings",
            json={
                "webhook_url": mask,
                "deadline_notice_minutes": 15,
                "daily_reminder_time": "08:00",
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(database.get_settings()["webhook_url"], legacy_http)
        self.assertEqual(database.get_settings()["deadline_notice_minutes"], 15)

        # 没有 path 的旧地址掩码只有 "****"，同样必须能回传保存。
        database.update_settings("https://open.feishu.cn", 30, "09:00")
        pathless_mask = self.client.get("/api/settings").json()["webhook_url"]
        self.assertEqual(pathless_mask, "****")
        saved = self.client.post(
            "/api/settings",
            json={
                "webhook_url": pathless_mask,
                "deadline_notice_minutes": 20,
                "daily_reminder_time": "08:15",
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(database.get_settings()["webhook_url"], "https://open.feishu.cn")
        self.assertEqual(database.get_settings()["deadline_notice_minutes"], 20)

    def test_legacy_http_mask_is_accepted_by_test_request_model(self) -> None:
        # “测试已保存的地址”会回传 GET 下发的掩码；旧库的 http:// 掩码不能
        # 在 pydantic 阶段被判 422，否则端点里的掩码解析分支永远走不到。
        from app.models import WebhookTestRequest

        masked = "http://open.feishu.cn/open-apis/bot/v2/hook/****abcd"
        self.assertEqual(WebhookTestRequest(webhook_url=masked).webhook_url, masked)

    def test_clear_webhook_conflicts_with_a_non_empty_url(self) -> None:
        hook_id = "11112222-3333-4444-5555-666677778888"
        body = {
            "webhook_url": f"https://open.feishu.cn/open-apis/bot/v2/hook/{hook_id}",
            "deadline_notice_minutes": 30,
            "daily_reminder_time": "09:00",
        }
        self.assertEqual(self.client.post("/api/settings", json=body).status_code, 200)

        response = self.client.post("/api/settings", json={**body, "clear_webhook": True})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(database.get_settings()["webhook_url"], body["webhook_url"])

    def test_blank_webhook_without_clear_flag_cannot_silently_clear(self) -> None:
        hook_id = "11112222-3333-4444-5555-666677778888"
        body = {
            "webhook_url": f"https://open.feishu.cn/open-apis/bot/v2/hook/{hook_id}",
            "deadline_notice_minutes": 30,
            "daily_reminder_time": "09:00",
        }
        self.assertEqual(self.client.post("/api/settings", json=body).status_code, 200)

        # 文档说「留空 = 保持」，所以空串不能变成静默清库；要清必须显式声明。
        response = self.client.post(
            "/api/settings", json={**body, "webhook_url": "", "deadline_notice_minutes": 5}
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("clear_webhook", response.json()["detail"])
        self.assertEqual(database.get_settings()["webhook_url"], body["webhook_url"])
        self.assertEqual(database.get_settings()["deadline_notice_minutes"], 30)

    def test_connectivity_test_resolves_the_masked_webhook(self) -> None:
        hook_id = "11112222-3333-4444-5555-666677778888"
        hook = f"https://open.feishu.cn/open-apis/bot/v2/hook/{hook_id}"
        self.assertEqual(
            self.client.post(
                "/api/settings",
                json={
                    "webhook_url": hook,
                    "deadline_notice_minutes": 30,
                    "daily_reminder_time": "09:00",
                },
            ).status_code,
            200,
        )
        masked = self.client.get("/api/settings").json()["webhook_url"]
        with patch(
            "app.main.reminder_service.send_test_message",
            return_value=WebhookDelivery(True, "测试消息已发送"),
        ) as send:
            response = self.client.post("/api/settings/test", json={"webhook_url": masked})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(hook_id, response.text)
        send.assert_called_once_with(hook)

    def test_connectivity_test_maps_failures_to_http_statuses(self) -> None:
        hook = "https://open.feishu.cn/open-apis/bot/v2/hook/connectivity"

        upstream = HTTPError(hook, 503, "Service Unavailable", {}, None)
        with patch("app.reminder._open_webhook_request", side_effect=upstream):
            response = self.client.post("/api/settings/test", json={"webhook_url": hook})
        self.assertEqual(response.status_code, 502, response.text)
        self.assertNotIn("Service Unavailable", response.text)

        timed_out = URLError(TimeoutError("timed out"))
        with patch("app.reminder._open_webhook_request", side_effect=timed_out):
            response = self.client.post("/api/settings/test", json={"webhook_url": hook})
        self.assertEqual(response.status_code, 504, response.text)

        business = WebhookDelivery(False, "飞书返回错误码 19021", "business")
        with patch("app.main.reminder_service.send_test_message", return_value=business):
            response = self.client.post("/api/settings/test", json={"webhook_url": hook})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["detail"], "飞书返回错误码 19021")

    def test_whitespace_only_title_is_rejected_for_direct_mutations(self) -> None:
        from fastapi import HTTPException

        from app.main import _build_task_mutation

        task = self._create_task()
        existing = database.get_task(int(task["id"]))
        self.assertIsNotNone(existing)
        with self.assertRaises(HTTPException) as raised:
            _build_task_mutation(existing, {"title": "   "})  # type: ignore[arg-type]
        self.assertEqual(raised.exception.status_code, 400)

    def test_invalid_payloads_are_rejected(self) -> None:
        blank = self.client.post("/api/tasks", json={"title": " ", "start_at": "2026-07-19T10:00"})
        self.assertEqual(blank.status_code, 422)

        task = self._create_task()
        task_id = int(task["id"])
        invalid_window = self.client.put(
            f"/api/tasks/{task_id}", json={"end_at": "2026-07-19T09:00"}
        )
        self.assertEqual(invalid_window.status_code, 400)

        invalid_settings = self.client.post(
            "/api/settings",
            json={
                "webhook_url": "file:///tmp/hook",
                "deadline_notice_minutes": 0,
                "daily_reminder_time": "25:00",
            },
        )
        self.assertEqual(invalid_settings.status_code, 422)

        non_padded_time = self.client.post(
            "/api/settings",
            json={"webhook_url": "", "deadline_notice_minutes": 30, "daily_reminder_time": "9:00"},
        )
        self.assertEqual(non_padded_time.status_code, 200, non_padded_time.text)
        self.assertEqual(non_padded_time.json()["daily_reminder_time"], "09:00")

        impossible_time = self.client.post(
            "/api/settings",
            json={"webhook_url": "", "deadline_notice_minutes": 30, "daily_reminder_time": "24:00"},
        )
        self.assertEqual(impossible_time.status_code, 422)

    def test_missing_tasks_return_not_found(self) -> None:
        self.assertEqual(
            self.client.put("/api/tasks/999", json={"title": "missing"}).status_code, 404
        )
        self.assertEqual(self.client.delete("/api/tasks/999").status_code, 404)

    def test_cross_origin_requests_are_not_authorized(self) -> None:
        response = self.client.options(
            "/api/tasks",
            headers={
                "Origin": "https://untrusted.example",
                "Access-Control-Request-Method": "POST",
            },
        )
        self.assertNotIn("access-control-allow-origin", response.headers)

    def test_api_responses_disable_caching_and_add_security_headers(self) -> None:
        response = self.client.get("/api/settings")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("cache-control"), "no-store")
        self.assertEqual(response.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(response.headers.get("x-frame-options"), "DENY")
        self.assertEqual(response.headers.get("referrer-policy"), "no-referrer")

    def test_all_responses_disable_caching(self) -> None:
        # no-store 已从 /api/* 扩面到全部响应：静态资源、HTML 页以及错误页
        # 都可能带出任务文本或 webhook 状态，一律不允许缓存。
        for path in (
            "/",
            "/tasks",
            "/api/tasks",
            "/api/settings",
            "/static/app.js",
            "/static/styles.css",
            "/missing-page-404",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertIn(response.status_code, (200, 404), response.text)
                values = response.headers.get_list("cache-control")
                self.assertEqual(values, ["no-store"], f"{path} 的 cache-control={values}")

    def test_all_responses_send_strict_csp(self) -> None:
        for path in ("/", "/tasks", "/api/tasks", "/static/app.js", "/static/styles.css"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, response.text)
                csp = response.headers.get("content-security-policy")
                self.assertIsNotNone(csp, f"{path} 缺少 content-security-policy")
                assert csp is not None  # 只为类型收窄，unittest 断言已覆盖
                directives = [part.strip() for part in csp.split(";")]
                for required in CSP_REQUIRED_DIRECTIVES:
                    self.assertIn(required, directives)
                # 严格性回归护栏：不允许悄悄放宽
                self.assertNotIn("unsafe-inline", csp)
                self.assertNotIn("unsafe-eval", csp)
                self.assertNotIn("*", csp)

    def test_frame_ancestors_stays_in_sync_with_x_frame_options(self) -> None:
        csp = self.client.get("/").headers.get("content-security-policy", "")
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertEqual(self.client.get("/").headers.get("x-frame-options"), "DENY")

    def test_api_docs_and_openapi_schema_are_not_served(self) -> None:
        # 行为变更：/docs、/redoc 会拉 CDN 与内联脚本，与严格 CSP 冲突；
        # /openapi.json 虽为纯 JSON（不涉及 CSP），但匿名可读会把全部路由与
        # 请求/响应模型（含 /api/settings、/api/settings/test）交给未授权方，
        # 等于免费侦察。三者一律不对外提供。
        self.assertIsNone(app.docs_url)
        self.assertIsNone(app.redoc_url)
        self.assertIsNone(app.openapi_url)
        self.assertEqual(self.client.get("/docs").status_code, 404)
        self.assertEqual(self.client.get("/redoc").status_code, 404)
        schema = self.client.get("/openapi.json")
        self.assertEqual(schema.status_code, 404, schema.text)
        # 契约仍可在离屏（本地会话）生成，供发布期客户端生成使用。
        self.assertEqual(app.openapi()["info"]["version"], "0.4.0")

    def test_static_assets_stay_compatible_with_the_csp(self) -> None:
        """CSP 的前提必须由测试锁死，不能只靠一次人工 grep。"""
        for page in sorted(STATIC_DIR.glob("*.html")):
            text = page.read_text(encoding="utf-8")
            with self.subTest(file=page.name):
                self.assertNotRegex(text, r"<script(?![^>]*\bsrc=)[^>]*>")  # 无内联脚本
                self.assertNotRegex(text, r"\son[a-z]+\s*=")  # 无内联事件处理器
                self.assertNotRegex(text, r"<style[\s>]")  # 无内联样式块
                self.assertNotIn('style="', text)  # 无内联样式属性
                self.assertNotRegex(text, r'(?:src|href)="https?://')  # 无第三方资源
        for script in sorted(STATIC_DIR.glob("*.js")):
            text = script.read_text(encoding="utf-8")
            with self.subTest(file=script.name):
                self.assertNotIn("eval(", text)
                self.assertNotIn("new Function(", text)
                self.assertNotIn(".style.", text)

    def test_webhook_policy_rejects_http_and_unapproved_hosts(self) -> None:
        base = {"deadline_notice_minutes": 30, "daily_reminder_time": "09:00"}
        insecure = self.client.post(
            "/api/settings", json={**base, "webhook_url": "http://open.feishu.cn/hook"}
        )
        self.assertEqual(insecure.status_code, 422)

        unapproved = self.client.post(
            "/api/settings", json={**base, "webhook_url": "https://127.0.0.1/internal"}
        )
        self.assertEqual(unapproved.status_code, 422)

        official = self.client.post(
            "/api/settings",
            json={**base, "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/test"},
        )
        self.assertEqual(official.status_code, 200, official.text)


if __name__ == "__main__":
    unittest.main()
