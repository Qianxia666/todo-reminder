"""第八轮审计回归用例。

覆盖：
* mask_webhook_url 原样回显 netloc，历史行里内嵌的 URL 凭据会被发回浏览器；
* 未配置 Webhook 时 run_once 直接返回，过期提醒永远不会被退休，列表长期失真；
* daily 提醒的 claim 快照仍按原始字符串比较，与 start/end 的分钟精度口径不一致。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import database
from app.main import mask_webhook_url
from app.reminder import ReminderService


class MaskWebhookUserInfoTests(unittest.TestCase):
    def test_embedded_credentials_are_not_echoed(self) -> None:
        masked = mask_webhook_url(
            "https://leakuser:leakpass@open.feishu.cn/open-apis/bot/v2/hook/abcdef123456"
        )

        self.assertNotIn("leakuser", masked)
        self.assertNotIn("leakpass", masked)
        self.assertEqual(masked, "https://open.feishu.cn/open-apis/bot/v2/hook/****3456")

    def test_plain_url_keeps_host_and_token_suffix(self) -> None:
        masked = mask_webhook_url("https://open.feishu.cn/open-apis/bot/v2/hook/abcdef123456")

        self.assertEqual(masked, "https://open.feishu.cn/open-apis/bot/v2/hook/****3456")


class StaleRetirementWithoutWebhookTests(unittest.TestCase):
    def test_expire_runs_even_when_no_webhook_is_configured(self) -> None:
        service = ReminderService()

        with (
            patch(
                "app.reminder.database.get_settings",
                return_value={"webhook_url": ""},
            ),
            patch("app.reminder.database.expire_stale_notifications", return_value=2) as expire,
            patch("app.reminder.database.list_tasks_for_reminders") as list_tasks,
        ):
            service.run_once()

        expire.assert_called_once()
        list_tasks.assert_not_called()


class DailyClaimPrecisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        database.DB_PATH = Path(self.temp_dir.name) / "daily.db"
        database.init_db()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_title_edit_does_not_void_an_in_flight_daily_claim(self) -> None:
        task = database.create_task(
            {
                "title": "秒级历史任务",
                "description": None,
                "start_at": "2026-07-19T10:00:45+08:00",
                "start_all_day": 0,
                "end_at": "2026-07-19T12:00:45+08:00",
                "end_all_day": 0,
                "daily_reminder": 1,
            }
        )
        task_id = int(task["id"])
        key = database.daily_notification_key(task, "2026-07-19")

        # 投递期间用户只改了标题；同一次 PUT 把 start_at 归一化成分钟精度。
        database.update_task(
            task_id, {"title": "只改了标题", "start_at": "2026-07-19T10:00:00+08:00"}
        )

        self.assertIsNotNone(database.claim_notification_with_token(task_id, "daily", key, 90))

    def test_a_real_reschedule_still_rejects_the_stale_daily_claim(self) -> None:
        task = database.create_task(
            {
                "title": "秒级历史任务",
                "description": None,
                "start_at": "2026-07-19T10:00:45+08:00",
                "start_all_day": 0,
                "end_at": "2026-07-19T12:00:45+08:00",
                "end_all_day": 0,
                "daily_reminder": 1,
            }
        )
        task_id = int(task["id"])
        key = database.daily_notification_key(task, "2026-07-19")

        database.update_task(task_id, {"start_at": "2026-07-19T11:00:00+08:00"})

        self.assertIsNone(database.claim_notification_with_token(task_id, "daily", key, 90))


if __name__ == "__main__":
    unittest.main()
