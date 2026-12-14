from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, time
from email.message import Message
from http.client import IncompleteRead
from pathlib import Path
from typing import Self
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from app import database
from app.reminder import (
    MAX_WEBHOOK_RESPONSE_BYTES,
    MIN_CLAIM_TTL_SECONDS,
    ReminderService,
    WebhookDispatcher,
    WebhookRetryPolicy,
    _build_webhook_payload,
    _deliver_webhook_text,
    _feishu_signature,
    _parse_datetime,
    _parse_hhmm,
    _post_webhook_text,
)
from app.timezone import BEIJING_TZ


def _task(**overrides: object) -> dict[str, object]:
    task: dict[str, object] = {
        "id": 1,
        "title": "Daily boundary",
        "description": None,
        "start_at": "2026-07-19T10:00:00+08:00",
        "start_all_day": False,
        "end_at": "2026-07-19T17:00:00+08:00",
        "end_all_day": False,
        "start_notified": False,
        "end_notified": False,
        "daily_reminder": True,
        "last_daily_notified": None,
    }
    task.update(overrides)
    return task


def _no_sleep_dispatcher(policy: WebhookRetryPolicy | None = None) -> WebhookDispatcher:
    """Dispatcher whose backoff waits are recorded instead of blocking tests."""
    delays: list[float] = []

    def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    return WebhookDispatcher(policy or WebhookRetryPolicy(), sleep=fake_sleep)


class DailyReminderBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = ReminderService()
        self.reminder_time = time(9, 0, tzinfo=BEIJING_TZ)

    def test_does_not_send_before_exact_start_time(self) -> None:
        now = datetime(2026, 7, 19, 9, 30, tzinfo=BEIJING_TZ)
        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_daily(_task(), now, "https://example.com/hook", self.reminder_time)
        send.assert_not_called()

    def test_does_not_send_after_exact_end_time(self) -> None:
        now = datetime(2026, 7, 19, 17, 1, tzinfo=BEIJING_TZ)
        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_daily(_task(), now, "https://example.com/hook", self.reminder_time)
        send.assert_not_called()

    def test_can_send_during_configured_end_minute(self) -> None:
        now = datetime(2026, 7, 19, 17, 0, 30, tzinfo=BEIJING_TZ)
        end_minute_reminder = time(17, 0, tzinfo=BEIJING_TZ)
        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_daily(
                _task(), now, "https://example.com/hook", end_minute_reminder
            )
        send.assert_called_once()

    def test_sends_once_inside_task_window_after_reminder_time(self) -> None:
        now = datetime(2026, 7, 19, 10, 30, tzinfo=BEIJING_TZ)
        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_daily(_task(), now, "https://example.com/hook", self.reminder_time)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[1], "daily")
        self.assertTrue(send.call_args.args[2].startswith("v2|2026-07-19|"))
        self.assertEqual(send.call_args.args[3], "https://example.com/hook")
        self.assertEqual(send.call_args.kwargs["daily_date"], "2026-07-19")


class ReminderLifecycleTests(unittest.TestCase):
    """Due-time, timezone and repeat-trigger semantics of the three reminder kinds."""

    def setUp(self) -> None:
        self.service = ReminderService()
        self.reminder_time = time(9, 0, tzinfo=BEIJING_TZ)

    def test_start_reminder_waits_for_start_and_honours_flagged_slot(self) -> None:
        task = _task(start_at="2026-07-19T10:00:00+08:00")
        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_start(
                task,
                datetime(2026, 7, 19, 9, 59, 59, tzinfo=BEIJING_TZ),
                "https://example.com/hook",
            )
        send.assert_not_called()

        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_start(
                task, datetime(2026, 7, 19, 10, 0, 0, tzinfo=BEIJING_TZ), "https://example.com/hook"
            )
        send.assert_called_once()

        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_start(
                _task(start_notified=True),
                datetime(2026, 7, 19, 10, 0, 0, tzinfo=BEIJING_TZ),
                "https://example.com/hook",
            )
        send.assert_not_called()

    def test_all_day_start_reminder_is_skipped(self) -> None:
        # 全天开始归一为 00:00，没有值得推送的"开始这一刻"；也不应把
        # start_notified 置 1（发送状态由任务列表如实展示）。
        task = _task(start_at="2026-07-19T00:00:00+08:00", start_all_day=True)
        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_start(
                task,
                datetime(2026, 7, 19, 12, 0, tzinfo=BEIJING_TZ),
                "https://example.com/hook",
            )
        send.assert_not_called()

    def test_deadline_reminder_never_fires_before_start(self) -> None:
        # 提前提醒窗口（30 分钟）比任务本身还长：10:20 截止、10:00 开始的任务
        # 不能在 09:50 就收到截止提醒。
        task = _task(start_at="2026-07-19T10:00:00+08:00", end_at="2026-07-19T10:20:00+08:00")
        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_deadline(
                task,
                datetime(2026, 7, 19, 9, 55, tzinfo=BEIJING_TZ),
                "https://example.com/hook",
                30,
            )
        send.assert_not_called()

        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_deadline(
                task,
                datetime(2026, 7, 19, 10, 0, tzinfo=BEIJING_TZ),
                "https://example.com/hook",
                30,
            )
        send.assert_called_once()

    def test_deadline_reminder_opens_at_lead_time_not_earlier(self) -> None:
        task = _task(end_at="2026-07-19T17:00:00+08:00")
        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_deadline(
                task,
                datetime(2026, 7, 19, 16, 29, tzinfo=BEIJING_TZ),
                "https://example.com/hook",
                30,
            )
        send.assert_not_called()

        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_deadline(
                task,
                datetime(2026, 7, 19, 16, 30, tzinfo=BEIJING_TZ),
                "https://example.com/hook",
                30,
            )
        send.assert_called_once()

    def test_utc_stored_end_time_is_compared_as_an_instant(self) -> None:
        # 09:00Z is 17:00 Asia/Shanghai: the daily window must close on the
        # instant, not on the literal clock digits stored in SQLite.
        task = _task(end_at="2026-07-19T09:00:00+00:00")
        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_daily(
                task,
                datetime(2026, 7, 19, 17, 0, 30, tzinfo=BEIJING_TZ),
                "https://example.com/hook",
                self.reminder_time,
            )
        send.assert_called_once()

        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_daily(
                task,
                datetime(2026, 7, 19, 17, 1, 0, tzinfo=BEIJING_TZ),
                "https://example.com/hook",
                self.reminder_time,
            )
        send.assert_not_called()

    def test_all_day_task_is_still_remindable_in_its_final_minute(self) -> None:
        # All-day ends normalize to 23:59 (app/models.py:30-39); the final minute
        # of the day must not be lost to the second-precision end comparison.
        task = _task(
            start_at="2026-07-19T00:00:00+08:00",
            start_all_day=True,
            end_at="2026-07-19T23:59:00+08:00",
            end_all_day=True,
        )
        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_daily(
                task,
                datetime(2026, 7, 19, 23, 59, 30, tzinfo=BEIJING_TZ),
                "https://example.com/hook",
                time(23, 59, tzinfo=BEIJING_TZ),
            )
        send.assert_called_once()

    def test_daily_reminder_does_not_repeat_for_the_same_day(self) -> None:
        task = _task(last_daily_notified="2026-07-19")
        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_daily(
                task,
                datetime(2026, 7, 19, 10, 30, tzinfo=BEIJING_TZ),
                "https://example.com/hook",
                self.reminder_time,
            )
        send.assert_not_called()

    def test_daily_reminder_requires_opt_in(self) -> None:
        task = _task(daily_reminder=False)
        with patch.object(self.service, "_send_task_notification") as send:
            self.service._handle_daily(
                task,
                datetime(2026, 7, 19, 10, 30, tzinfo=BEIJING_TZ),
                "https://example.com/hook",
                self.reminder_time,
            )
        send.assert_not_called()


class NotificationSendTests(unittest.TestCase):
    def test_uses_claim_owner_token_for_completion(self) -> None:
        service = ReminderService()
        with (
            patch(
                "app.reminder.database.claim_notification_with_token", return_value="owner-token"
            ),
            patch("app.reminder._post_webhook_text", return_value=(True, "ok")),
            patch("app.reminder.database.complete_notification", return_value=True) as complete,
            patch("app.reminder.database.release_notification_claim") as release,
        ):
            result = service._send_task_notification(
                _task(), "start", "2026-07-19T10:00:00+08:00", "https://example.com/hook", "message"
            )

        self.assertTrue(result)
        self.assertEqual(complete.call_args.kwargs["claim_token"], "owner-token")
        release.assert_not_called()

    def test_failed_webhook_releases_only_its_own_claim(self) -> None:
        # Retries are exercised in tests/test_webhook_retry.py; here only the
        # claim bookkeeping matters, so the sleeper is a no-op.
        service = ReminderService(webhook_dispatcher=_no_sleep_dispatcher())
        with (
            patch(
                "app.reminder.database.claim_notification_with_token", return_value="owner-token"
            ),
            patch("app.reminder._post_webhook_text", return_value=(False, "unavailable")),
            patch("app.reminder.database.release_notification_claim") as release,
        ):
            result = service._send_task_notification(
                _task(), "start", "2026-07-19T10:00:00+08:00", "https://example.com/hook", "message"
            )

        self.assertFalse(result)
        release.assert_called_once_with(1, "start", "2026-07-19T10:00:00+08:00", "owner-token")


class WebhookRetryTests(unittest.TestCase):
    """交付语义：重试发生在一次投递内部（有退避、有上限），不是每个周期重来一次。"""

    def test_single_attempt_per_call_so_no_infinite_inner_retry(self) -> None:
        opener = Mock(side_effect=URLError("boom"))
        with patch("app.reminder._open_webhook_request", opener):
            success, detail = _post_webhook_text(
                "https://open.feishu.cn/open-apis/bot/v2/hook/test", "hello"
            )
        self.assertFalse(success)
        self.assertEqual(opener.call_count, 1)
        self.assertTrue(detail)

    def test_transport_failure_detail_does_not_leak_network_topology(self) -> None:
        # detail 会原样成为 POST /api/settings/test 的 HTTP 400 响应体。
        leaky = "proxy at 10.0.0.5:3128 refused; resolver 10.0.0.2; errno 111"
        opener = Mock(side_effect=URLError(leaky))
        with patch("app.reminder._open_webhook_request", opener):
            success, detail = _post_webhook_text(
                "https://open.feishu.cn/open-apis/bot/v2/hook/test", "hello"
            )
        self.assertFalse(success)
        self.assertNotIn("10.0.0.5", detail)
        self.assertNotIn("10.0.0.2", detail)
        self.assertNotIn("errno", detail)
        self.assertIn("Webhook", detail)

    def test_failure_is_retried_inside_the_delivery_not_by_reclaiming(self) -> None:
        service = ReminderService(webhook_dispatcher=_no_sleep_dispatcher())
        with (
            patch(
                "app.reminder.database.claim_notification_with_token",
                return_value="token-1",
            ) as claim,
            patch(
                "app.reminder._post_webhook_text",
                side_effect=[(False, "boom"), (True, "ok")],
            ) as post,
            patch("app.reminder.database.complete_notification", return_value=True) as complete,
            patch("app.reminder.database.release_notification_claim") as release,
        ):
            result = service._send_task_notification(
                _task(), "start", "2026-07-19T10:00:00+08:00", "https://example.com/hook", "message"
            )

        self.assertTrue(result)
        self.assertEqual(claim.call_count, 1)
        self.assertEqual(post.call_count, 2)
        release.assert_not_called()
        complete.assert_called_once()


class WorkerLifecycleTests(unittest.TestCase):
    def test_claim_ttl_cannot_be_shorter_than_webhook_safety_window(self) -> None:
        service = ReminderService(claim_ttl_seconds=1)
        self.assertEqual(service.claim_ttl_seconds, MIN_CLAIM_TTL_SECONDS)

    def test_stop_keeps_reference_to_worker_that_has_not_exited(self) -> None:
        service = ReminderService()
        thread = Mock()
        thread.is_alive.return_value = True
        service._thread = thread

        service.stop()

        self.assertIs(service._thread, thread)
        thread.join.assert_called_once()
        with patch("app.reminder.Thread") as thread_factory:
            service.start()
        thread_factory.assert_not_called()

    def test_stop_clears_reference_after_worker_exits(self) -> None:
        service = ReminderService()
        thread = Mock()
        thread.is_alive.return_value = False
        service._thread = thread

        service.stop()

        self.assertIsNone(service._thread)

    def test_start_resumes_worker_held_back_by_interrupted_stop(self) -> None:
        service = ReminderService()
        thread = Mock()
        thread.is_alive.return_value = True
        service._thread = thread
        service._stop_event.set()

        service.start()

        self.assertIs(service._thread, thread)
        self.assertFalse(service._stop_event.is_set())

    def test_start_spawns_new_worker_when_previous_thread_exited(self) -> None:
        service = ReminderService()
        thread = Mock()
        thread.is_alive.return_value = True
        service._thread = thread
        service._stop_event.set()
        # First join inside start(): still alive -> resume path is avoided by
        # reporting death on the second probe used to decide between resume and
        # restart.
        thread.is_alive.side_effect = [True, False]
        with patch("app.reminder.Thread") as thread_factory:
            service.start()
        thread_factory.assert_called_once()

    def test_invalid_stored_values_are_ignored(self) -> None:
        self.assertIsNone(_parse_datetime(123))  # type: ignore[arg-type]
        self.assertIsNone(_parse_hhmm({}))  # type: ignore[arg-type]


class FakeWebhookResponse:
    def __init__(self, body: dict[str, object], status: int = 200) -> None:
        self.status = status
        self._body = json.dumps(body).encode("utf-8")
        self.headers = Message()
        self.headers["Content-Type"] = "application/json; charset=utf-8"

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def getcode(self) -> int:
        return self.status

    def read(self, size: int = -1) -> bytes:
        return self._body if size < 0 else self._body[:size]


class WebhookResponseTests(unittest.TestCase):
    def test_rejects_business_error_in_successful_http_response(self) -> None:
        with patch(
            "app.reminder._open_webhook_request",
            return_value=FakeWebhookResponse({"code": 19001, "msg": "invalid"}),
        ):
            success, detail = _post_webhook_text(
                "https://open.feishu.cn/open-apis/bot/v2/hook/test", "hello"
            )
        self.assertFalse(success)
        # 远端原文（msg）不外泄，只回飞书错误码
        self.assertEqual(detail, "飞书返回错误码 19001")
        self.assertNotIn("invalid", detail)

    def test_failure_stage_is_classified_for_http_and_transport_errors(self) -> None:
        hook = "https://open.feishu.cn/open-apis/bot/v2/hook/test"
        upstream = HTTPError(hook, 500, "boom", {}, None)
        with patch("app.reminder._open_webhook_request", side_effect=upstream):
            result = _deliver_webhook_text(hook, "hello")
        self.assertFalse(result.success)
        self.assertEqual(result.failure, "upstream")
        self.assertNotIn("boom", result.detail)

        with patch(
            "app.reminder._open_webhook_request",
            side_effect=URLError(TimeoutError("timed out")),
        ):
            result = _deliver_webhook_text(hook, "hello")
        self.assertEqual(result.failure, "timeout")

        with patch(
            "app.reminder._open_webhook_request",
            side_effect=URLError("connection refused"),
        ):
            result = _deliver_webhook_text(hook, "hello")
        self.assertEqual(result.failure, "transport")

    def test_unreadable_error_body_is_reported_as_upstream_failure(self) -> None:
        """错误响应体被截断时 read() 抛 IncompleteRead，不能穿透成 500。"""
        hook = "https://open.feishu.cn/open-apis/bot/v2/hook/test"

        class _TruncatedHTTPError(HTTPError):
            def read(self, amt=None):
                raise IncompleteRead(b"partial")

        upstream = _TruncatedHTTPError(hook, 502, "bad gateway", {}, None)
        with patch("app.reminder._open_webhook_request", side_effect=upstream):
            result = _deliver_webhook_text(hook, "hello")

        self.assertFalse(result.success)
        self.assertEqual(result.failure, "upstream")
        self.assertNotIn("partial", result.detail)

    def test_accepts_successful_feishu_response(self) -> None:
        with patch(
            "app.reminder._open_webhook_request",
            return_value=FakeWebhookResponse({"code": 0, "msg": "ok"}),
        ):
            success, detail = _post_webhook_text(
                "https://open.feishu.cn/open-apis/bot/v2/hook/test", "hello"
            )
        self.assertTrue(success)
        self.assertEqual(detail, "ok")

    def test_rejects_invalid_webhook_without_network_call(self) -> None:
        network = Mock()
        with patch("app.reminder._open_webhook_request", network):
            success, _ = _post_webhook_text("file:///tmp/hook", "hello")
        self.assertFalse(success)
        network.assert_not_called()

    def test_rejects_non_official_host_by_default(self) -> None:
        network = Mock()
        with patch("app.reminder._open_webhook_request", network):
            success, detail = _post_webhook_text("https://example.com/hook", "hello")
        self.assertFalse(success)
        self.assertIn("安全策略", detail)
        network.assert_not_called()

    def test_rejects_http_webhook_by_default(self) -> None:
        network = Mock()
        with patch("app.reminder._open_webhook_request", network):
            success, _ = _post_webhook_text("http://open.feishu.cn/hook", "hello")
        self.assertFalse(success)
        network.assert_not_called()

    def test_custom_https_host_can_be_explicitly_allowed(self) -> None:
        with (
            patch.dict(os.environ, {"TODO_ALLOWED_WEBHOOK_HOSTS": "hooks.example.com"}),
            patch(
                "app.reminder._open_webhook_request",
                return_value=FakeWebhookResponse({"code": 0, "msg": "ok"}),
            ),
        ):
            success, detail = _post_webhook_text("https://hooks.example.com/custom", "hello")
        self.assertTrue(success)
        self.assertEqual(detail, "ok")

    def test_rejects_oversized_webhook_response(self) -> None:
        response = FakeWebhookResponse({"code": 0})
        response._body = b"x" * (MAX_WEBHOOK_RESPONSE_BYTES + 1)
        with patch("app.reminder._open_webhook_request", return_value=response):
            success, detail = _post_webhook_text(
                "https://open.feishu.cn/open-apis/bot/v2/hook/test", "hello"
            )
        self.assertFalse(success)
        self.assertEqual(detail, "Webhook 返回内容过大")

    def test_rejects_non_json_200_response_to_avoid_false_delivery(self) -> None:
        response = FakeWebhookResponse({"code": 0})
        response._body = b"<html>proxy login page</html>"
        with patch("app.reminder._open_webhook_request", return_value=response):
            success, detail = _post_webhook_text(
                "https://open.feishu.cn/open-apis/bot/v2/hook/test", "hello"
            )
        self.assertFalse(success)
        self.assertEqual(detail, "Webhook 返回格式不正确")

    def test_rejects_json_without_business_status_code(self) -> None:
        with patch(
            "app.reminder._open_webhook_request",
            return_value=FakeWebhookResponse({"message": "unexpected"}),
        ):
            success, _ = _post_webhook_text(
                "https://open.feishu.cn/open-apis/bot/v2/hook/test", "hello"
            )
        self.assertFalse(success)

    def test_protocol_error_is_reported_as_failure(self) -> None:
        from http.client import IncompleteRead

        response = FakeWebhookResponse({"code": 0})
        response.read = Mock(side_effect=IncompleteRead(b""))  # type: ignore[method-assign]
        with patch("app.reminder._open_webhook_request", return_value=response):
            success, detail = _post_webhook_text(
                "https://open.feishu.cn/open-apis/bot/v2/hook/test", "hello"
            )
        self.assertFalse(success)
        self.assertTrue(detail)


class FeishuSignatureTests(unittest.TestCase):
    """出站签名：飞书机器人开启「签名校验」时必须携带 timestamp + sign。"""

    URL = "https://open.feishu.cn/open-apis/bot/v2/hook/test"

    def test_signature_matches_feishu_documented_algorithm(self) -> None:
        # Vector cross-checked independently with
        # openssl dgst -sha256 -hmac "1700000000\ntest-secret" over an empty message.
        self.assertEqual(
            _feishu_signature(1700000000, "test-secret"),
            "mbm4Y4oluIPQ00qlBIhX8vAZ0EKv3nw0LuTb91jPL84=",
        )

    def test_unsigned_payload_when_no_secret_is_configured(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            payload = _build_webhook_payload("hello")
        self.assertEqual(payload, {"msg_type": "text", "content": {"text": "hello"}})

    def test_payload_is_signed_with_a_fresh_timestamp(self) -> None:
        with patch.dict(os.environ, {"TODO_FEISHU_WEBHOOK_SECRET": "test-secret"}):
            payload = _build_webhook_payload("hello")
        sent_at = int(payload["timestamp"])
        self.assertLessEqual(abs(sent_at - int(datetime.now(BEIJING_TZ).timestamp())), 60)
        self.assertEqual(payload["sign"], _feishu_signature(sent_at, "test-secret"))
        self.assertEqual(len(payload["sign"]), 44)

    def test_timestamp_is_generated_at_send_time(self) -> None:
        with (
            patch.dict(os.environ, {"TODO_FEISHU_WEBHOOK_SECRET": "test-secret"}),
            patch("app.reminder.time.time", return_value=1700000000),
        ):
            payload = _build_webhook_payload("hello")
        self.assertEqual(payload["timestamp"], "1700000000")
        self.assertEqual(payload["sign"], "mbm4Y4oluIPQ00qlBIhX8vAZ0EKv3nw0LuTb91jPL84=")

    def test_secret_is_used_but_never_leaked_into_the_body(self) -> None:
        with patch.dict(os.environ, {"TODO_FEISHU_WEBHOOK_SECRET": "s3cr3t-value"}):
            payload = _build_webhook_payload("hello", timestamp=1700000000)
        self.assertNotIn("s3cr3t-value", json.dumps(payload))
        self.assertNotEqual(payload["sign"], _feishu_signature(1700000000, "other-secret"))

    def test_http_body_actually_carries_the_signature(self) -> None:
        captured: dict[str, object] = {}

        def fake_open(request: object) -> FakeWebhookResponse:
            captured["body"] = json.loads(request.data)  # type: ignore[attr-defined]
            return FakeWebhookResponse({"code": 0, "msg": "ok"})

        with (
            patch.dict(os.environ, {"TODO_FEISHU_WEBHOOK_SECRET": "test-secret"}),
            patch("app.reminder._open_webhook_request", side_effect=fake_open),
        ):
            success, _ = _post_webhook_text(self.URL, "hello")

        self.assertTrue(success)
        body = captured["body"]
        assert isinstance(body, dict)
        self.assertEqual(body["content"], {"text": "hello"})
        self.assertEqual(body["sign"], _feishu_signature(int(body["timestamp"]), "test-secret"))


class StaleReminderWindowTests(unittest.TestCase):
    """重启后不得把错过时间窗太久的提醒补推给用户。"""

    NOW = datetime(2026, 7, 19, 12, 0, tzinfo=BEIJING_TZ)

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        database.DB_PATH = Path(self.temp_dir.name) / "stale-service.db"
        database.init_db()
        database.update_settings(
            "https://open.feishu.cn/open-apis/bot/v2/hook/stale-window-test", 30, "09:00"
        )
        self.service = ReminderService()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_run_once_retires_a_stale_task_instead_of_pushing_it(self) -> None:
        task = database.create_task(
            {
                "title": "Two days late",
                "description": None,
                "start_at": "2026-07-17T10:00:00+08:00",
                "start_all_day": 0,
                "end_at": "2026-07-17T18:00:00+08:00",
                "end_all_day": 0,
                "daily_reminder": 0,
            }
        )

        with (
            patch("app.reminder.now_in_beijing", return_value=self.NOW),
            patch.object(self.service, "_send_task_notification") as send,
        ):
            self.service.run_once()

        send.assert_not_called()
        updated = database.get_task(int(task["id"]))
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertTrue(updated["start_notified"])
        self.assertTrue(updated["end_notified"])

    def test_run_once_keeps_all_day_start_unnotified(self) -> None:
        # 全天任务的 00:00 开始时刻早已超出 1 小时 stale 窗口，但它本就不发开始
        # 提醒，因此不能被 stale 逻辑伪造成"已发送"。
        task = database.create_task(
            {
                "title": "All day",
                "description": None,
                "start_at": "2026-07-19T00:00:00+08:00",
                "start_all_day": 1,
                "end_at": "2026-07-19T23:59:00+08:00",
                "end_all_day": 1,
                "daily_reminder": 0,
            }
        )

        with (
            patch("app.reminder.now_in_beijing", return_value=self.NOW),
            patch.object(self.service, "_send_task_notification") as send,
        ):
            self.service.run_once()

        send.assert_not_called()
        updated = database.get_task(int(task["id"]))
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertFalse(updated["start_notified"])
        self.assertFalse(updated["end_notified"])

    def test_run_once_still_pushes_a_reminder_inside_the_window(self) -> None:
        task = database.create_task(
            {
                "title": "Just due",
                "description": None,
                "start_at": "2026-07-19T11:59:00+08:00",
                "start_all_day": 0,
                "end_at": "2026-07-19T13:00:00+08:00",
                "end_all_day": 0,
                "daily_reminder": 0,
            }
        )

        with (
            patch("app.reminder.now_in_beijing", return_value=self.NOW),
            patch.object(self.service, "_send_task_notification") as send,
        ):
            self.service.run_once()

        send.assert_called_once()
        called_type = send.call_args.args[1]
        self.assertEqual(called_type, "start")
        self.assertEqual(send.call_args.args[0]["id"], task["id"])


if __name__ == "__main__":
    unittest.main()
