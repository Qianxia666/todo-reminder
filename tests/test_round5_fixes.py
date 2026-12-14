"""第五轮审计回归用例。

覆盖：
* 历史无时区时间戳被 SQLite 当成 UTC，与 Python 侧「naive = 北京时间」相差 8 小时；
* Webhook 读响应体只受单次 socket 超时约束，慢速对端可以钉死调度线程；
* 重试预算只累计 sleep、不累计 I/O，慢投递会让重试越过 claim 窗口；
* 截止提醒在晚发时仍写「提前 N 分钟」，与真实剩余时间相反；
* 时间窗校验用秒级精度，而入库截断到分钟，合法输入被误判为倒序。
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app import database
from app.models import TaskCreate
from app.reminder import (
    ReminderService,
    WebhookDispatcher,
    WebhookRetryPolicy,
    _read_webhook_body,
)
from app.timezone import BEIJING_TZ


class LegacyTimestampMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        database.DB_PATH = Path(self.temp_dir.name) / "legacy.db"
        database.init_db()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_naive_timestamps_are_migrated_to_beijing_offset(self) -> None:
        conn = sqlite3.connect(database.DB_PATH)
        try:
            conn.execute(
                """
                INSERT INTO tasks (title, start_at, end_at, created_at, updated_at)
                VALUES ('legacy', '2026-12-14T09:00', '2026-12-14T18:00', ?, ?)
                """,
                ("2026-12-14T08:00:00+08:00", "2026-12-14T08:00:00+08:00"),
            )
            conn.commit()
        finally:
            conn.close()

        database.init_db()

        conn = sqlite3.connect(database.DB_PATH)
        try:
            start_at, end_at = conn.execute(
                "SELECT start_at, end_at FROM tasks WHERE title = 'legacy'"
            ).fetchone()
            delta_days = conn.execute(
                "SELECT julianday(end_at) - julianday(start_at) FROM tasks WHERE title = 'legacy'"
            ).fetchone()[0]
        finally:
            conn.close()

        self.assertTrue(start_at.endswith("+08:00"))
        self.assertTrue(end_at.endswith("+08:00"))
        # 09:00 与 18:00 北京时间相差 9 小时；若仍被当成 UTC，差值会偏差 8 小时。
        self.assertAlmostEqual(delta_days, 9 / 24, places=4)

    def test_migration_is_idempotent(self) -> None:
        conn = sqlite3.connect(database.DB_PATH)
        try:
            conn.execute(
                """
                INSERT INTO tasks (title, start_at, end_at, created_at, updated_at)
                VALUES ('legacy', '2026-12-14T09:00', NULL, ?, ?)
                """,
                ("2026-12-14T08:00:00+08:00", "2026-12-14T08:00:00+08:00"),
            )
            conn.commit()
        finally:
            conn.close()

        database.init_db()
        database.init_db()

        conn = sqlite3.connect(database.DB_PATH)
        try:
            value = conn.execute("SELECT start_at FROM tasks WHERE title = 'legacy'").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(value, "2026-12-14T09:00+08:00")


class WebhookReadDeadlineTests(unittest.TestCase):
    def test_slow_stream_trips_the_total_read_deadline(self) -> None:
        class Trickle:
            def read1(self, _size: int) -> bytes:
                return b"x"

        class StepClock:
            def __init__(self) -> None:
                self.now = 0.0

            def __call__(self) -> float:
                self.now += 4.0
                return self.now

        with (
            patch("app.reminder.time.monotonic", StepClock()),
            patch("app.reminder.WEBHOOK_TIMEOUT_SECONDS", 5.0),
        ):
            with self.assertRaises(TimeoutError):
                _read_webhook_body(Trickle())


class RetryBudgetCountsIoTests(unittest.TestCase):
    def test_slow_delivery_consumes_the_retry_budget(self) -> None:
        class FakeClock:
            def __init__(self) -> None:
                self.now = 0.0

            def __call__(self) -> float:
                return self.now

            def advance(self, seconds: float) -> None:
                self.now += seconds

        clock = FakeClock()
        calls = []

        def sender(_webhook: str, _message: str) -> tuple[bool, str]:
            calls.append(1)
            clock.advance(9.0)  # 一次投递的 I/O 耗时
            return False, "boom"

        dispatcher = WebhookDispatcher(
            policy=WebhookRetryPolicy(
                base_delay=1.0, factor=1.0, max_attempts=5, budget_seconds=10.0
            ),
            sender=sender,
            sleep=lambda _seconds: None,
            clock=clock,
        )

        success, _ = dispatcher.deliver("https://example.test/hook", "hello")

        self.assertFalse(success)
        # 不把 I/O 计入预算时会跑满 5 次；计入后第二次就超出 10s 预算。
        self.assertEqual(len(calls), 2)


class DeadlineNoticeWordingTests(unittest.TestCase):
    def test_late_notice_reports_remaining_time_instead_of_configured_lead(self) -> None:
        now = datetime(2026, 12, 14, 12, 0, tzinfo=BEIJING_TZ)
        task = {
            "id": 1,
            "title": "晚发提醒",
            "description": None,
            "start_at": "2026-12-14T09:00:00+08:00",
            "start_all_day": 0,
            "end_at": (now + timedelta(minutes=2)).isoformat(),
            "end_all_day": 0,
            "end_notified": 0,
            "daily_reminder": 0,
        }
        captured = {}

        service = ReminderService()
        with patch.object(
            service,
            "_send_task_notification",
            side_effect=lambda _task, _kind, _key, _hook, message: captured.update(message=message),
        ):
            service._handle_deadline(task, now, "https://example.test/hook", 1440)

        self.assertIn("剩余 2 分钟", captured["message"])
        self.assertNotIn("提前 1440 分钟", captured["message"])


class MinutePrecisionValidationTests(unittest.TestCase):
    def test_seconds_that_normalize_to_the_same_minute_are_accepted(self) -> None:
        task = TaskCreate(
            title="秒级输入",
            start_at="2026-12-14T10:00:45+08:00",
            end_at="2026-12-14T10:00:30+08:00",
        )
        self.assertEqual(task.start_at.minute, 0)

    def test_real_reverse_order_is_still_rejected(self) -> None:
        with self.assertRaises(ValueError):
            TaskCreate(
                title="真实倒序",
                start_at="2026-12-14T10:01:00+08:00",
                end_at="2026-12-14T10:00:30+08:00",
            )
