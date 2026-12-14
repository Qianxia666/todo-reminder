"""第九轮审计回归用例。

覆盖：
* 设置读取路径对脏数据的兜底只做了 webhook_url，非法 deadline_notice_minutes /
  daily_reminder_time 会让 GET/POST /api/settings 整体 500；
* Webhook 成功响应用上游声明的不存在 charset 解码时抛 LookupError，穿透成 500。
"""

from __future__ import annotations

import unittest
from email.message import Message
from unittest.mock import patch

from app.main import _settings_view
from app.reminder import _post_webhook_text
from tests.test_reminder import FakeWebhookResponse

HOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/test"


class SettingsViewFallbackTests(unittest.TestCase):
    def test_invalid_values_fall_back_to_defaults(self) -> None:
        view = _settings_view(
            {
                "webhook_url": "",
                "deadline_notice_minutes": "not-a-number",
                "daily_reminder_time": "25:99",
            }
        )

        self.assertEqual(view.deadline_notice_minutes, 30)
        self.assertEqual(view.daily_reminder_time, "09:00")

    def test_out_of_range_minutes_fall_back(self) -> None:
        view = _settings_view(
            {
                "webhook_url": "",
                "deadline_notice_minutes": 999999,
                "daily_reminder_time": "07:30",
            }
        )

        self.assertEqual(view.deadline_notice_minutes, 30)
        self.assertEqual(view.daily_reminder_time, "07:30")

    def test_valid_values_are_preserved(self) -> None:
        view = _settings_view(
            {
                "webhook_url": "",
                "deadline_notice_minutes": 45,
                "daily_reminder_time": "08:15",
            }
        )

        self.assertEqual(view.deadline_notice_minutes, 45)
        self.assertEqual(view.daily_reminder_time, "08:15")


class BogusCharsetResponse(FakeWebhookResponse):
    def __init__(self) -> None:
        super().__init__({"code": 0})
        self.headers = Message()
        self.headers["Content-Type"] = "application/json; charset=bogus"


class WebhookUnknownCharsetTests(unittest.TestCase):
    def test_unknown_charset_does_not_raise_lookup_error(self) -> None:
        with patch(
            "app.reminder._open_webhook_request",
            return_value=BogusCharsetResponse(),
        ):
            success, _detail = _post_webhook_text(HOOK, "hello")

        self.assertTrue(success)


if __name__ == "__main__":
    unittest.main()
