"""第六轮审计回归用例。

覆盖：``PUT /api/tasks/{id}`` 显式提交 ``null`` 给布尔开关时，旧实现用
``bool(None)`` 静默当成 ``false``——全天任务被降级成 00:00 定时任务，
``daily_reminder`` 被关掉，还会触发「改期」重置已发送状态。
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import database
from app.main import app


class NullBooleanPatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        database.DB_PATH = Path(self.temp_dir.name) / "round6.db"
        database.init_db()
        env = patch.dict(os.environ, {"TODO_API_TOKEN": ""})
        env.start()
        self.addCleanup(env.stop)
        self.client = TestClient(app)
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200, page.text)
        self.client.headers["x-csrf-token"] = self.client.cookies["todo_csrf"]

    def tearDown(self) -> None:
        self.client.close()
        self.temp_dir.cleanup()

    def _create_all_day_task(self) -> dict:
        response = self.client.post(
            "/api/tasks",
            json={
                "title": "全天任务",
                "start_at": "2026-08-01",
                "start_all_day": True,
                "end_at": "2026-08-02",
                "end_all_day": True,
                "daily_reminder": True,
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_explicit_null_start_all_day_is_rejected(self) -> None:
        task = self._create_all_day_task()

        response = self.client.put(f"/api/tasks/{task['id']}", json={"start_all_day": None})

        self.assertEqual(response.status_code, 400, response.text)
        stored = self.client.get("/api/tasks").json()[0]
        self.assertTrue(stored["start_all_day"], "被拒绝的请求不得把全天任务改成定时任务")
        self.assertTrue(stored["daily_reminder"])

    def test_explicit_null_daily_reminder_is_rejected(self) -> None:
        task = self._create_all_day_task()

        response = self.client.put(f"/api/tasks/{task['id']}", json={"daily_reminder": None})

        self.assertEqual(response.status_code, 400, response.text)
        stored = self.client.get("/api/tasks").json()[0]
        self.assertTrue(stored["daily_reminder"], "被拒绝的请求不得关闭每日提醒")


if __name__ == "__main__":
    unittest.main()
