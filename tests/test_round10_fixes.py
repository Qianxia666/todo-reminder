"""第十轮审计回归用例。

覆盖：调度层读取 deadline_notice_minutes 时必须和接口校验共用 7 天上限。
库里的历史脏值（如 10**18）若原样参与 timedelta 会抛 OverflowError，
该任务的截止提醒每轮都会静默失败。
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from app import database
from app.models import MAX_DEADLINE_NOTICE_MINUTES
from app.reminder import ReminderService
from app.timezone import BEIJING_TZ


class DeadlineLeadClampTests(unittest.TestCase):
    NOW = datetime(2026, 7, 19, 12, 0, tzinfo=BEIJING_TZ)

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        database.DB_PATH = Path(self.temp_dir.name) / "round10-clamp.db"
        database.init_db()
        self.service = ReminderService()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_huge_stored_lead_is_clamped_instead_of_overflowing(self) -> None:
        database.update_settings(
            "https://open.feishu.cn/open-apis/bot/v2/hook/round10-clamp",
            10**18,
            "09:00",
        )
        database.create_task(
            {
                "title": "Huge lead",
                "description": None,
                "start_at": "2026-07-19T10:00:00+08:00",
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

        # 未收敛时 timedelta 溢出，整轮不会发出任何提醒。
        send.assert_called_once()
        self.assertEqual(send.call_args.args[1], "end")

    def test_limit_matches_settings_api_contract(self) -> None:
        self.assertEqual(MAX_DEADLINE_NOTICE_MINUTES, 10080)


if __name__ == "__main__":
    unittest.main()
