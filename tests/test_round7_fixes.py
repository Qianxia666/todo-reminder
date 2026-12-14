"""第七轮审计回归用例。

覆盖：
* 历史秒级 start_at 在无关编辑后会被归一化成分钟精度，而进行中的提醒 claim
  仍带着旧字符串：完成时按字符串比较失败 -> claim 被删、start_notified 仍为 0，
  下一轮会把同一条提醒再发一次；
* 库内历史非法 webhook_url 会让 GET/POST /api/settings 直接 500，且前端无法自救。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import database
from app.main import app


class NotificationKeyDriftTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        database.DB_PATH = Path(self.temp_dir.name) / "drift.db"
        database.init_db()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _create_legacy_task(self) -> dict[str, object]:
        # 模拟第二版 API 之前写入的秒级时间戳。
        return database.create_task(
            {
                "title": "秒级历史任务",
                "description": None,
                "start_at": "2026-07-19T10:00:45+08:00",
                "start_all_day": 0,
                "end_at": "2026-07-19T12:00:45+08:00",
                "end_all_day": 0,
                "daily_reminder": 0,
            }
        )

    def test_title_edit_does_not_resend_an_in_flight_start_reminder(self) -> None:
        task = self._create_legacy_task()
        task_id = int(task["id"])
        key = str(task["start_at"])
        token = database.claim_notification_with_token(task_id, "start", key, 90)
        self.assertIsNotNone(token)

        # 投递期间用户只改了标题；同一次 PUT 把 start_at 归一化成分钟精度。
        database.update_task(
            task_id, {"title": "只改了标题", "start_at": "2026-07-19T10:00:00+08:00"}
        )

        self.assertTrue(database.complete_notification(task_id, "start", key, claim_token=token))
        self.assertTrue(database.get_task(task_id)["start_notified"])
        # 已发送后同一分钟不能再被认领。
        self.assertIsNone(
            database.claim_notification_with_token(
                task_id, "start", "2026-07-19T10:00:00+08:00", 90
            )
        )

    def test_a_real_reschedule_still_rejects_the_stale_claim(self) -> None:
        task = self._create_legacy_task()
        task_id = int(task["id"])
        key = str(task["start_at"])
        token = database.claim_notification_with_token(task_id, "start", key, 90)
        self.assertIsNotNone(token)

        database.update_task(task_id, {"start_at": "2026-07-19T11:00:00+08:00"})

        self.assertFalse(database.complete_notification(task_id, "start", key, claim_token=token))
        self.assertFalse(database.get_task(task_id)["start_notified"])


class InvalidStoredWebhookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        database.DB_PATH = Path(self.temp_dir.name) / "settings.db"
        database.init_db()
        env = patch.dict(os.environ, {"TODO_API_TOKEN": ""})
        env.start()
        self.addCleanup(env.stop)
        self.client = TestClient(app)
        self.assertEqual(self.client.get("/").status_code, 200)
        self.client.headers["x-csrf-token"] = self.client.cookies["todo_csrf"]

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_settings_read_survives_a_corrupt_legacy_url(self) -> None:
        with closing(sqlite3.connect(database.DB_PATH)) as conn:
            conn.execute("UPDATE settings SET webhook_url = ? WHERE id = 1", ("http://[",))
            conn.commit()

        response = self.client.get("/api/settings")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["webhook_url"], "****")
