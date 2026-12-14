"""第十一轮审计回归用例。

覆盖：库里的越界/非法提前量必须在设置页与调度层得到同一个值。此前设置页把
越界值回落到 30 分钟、调度层却钳到 7 天上限，页面显示的配置与实际推送行为
相反；两处现在共用 ``coerce_deadline_notice_minutes``，越界值统一回落默认值。
"""

from __future__ import annotations

import unittest

from app.main import _settings_view
from app.models import (
    MAX_DEADLINE_NOTICE_MINUTES,
    coerce_deadline_notice_minutes,
)


def _settings(minutes: object) -> dict[str, object]:
    return {
        "webhook_url": "",
        "deadline_notice_minutes": minutes,
        "daily_reminder_time": "09:00",
    }


class DeadlineMinutesConsistencyTests(unittest.TestCase):
    def test_helper_defaults_oversized_value(self) -> None:
        self.assertEqual(coerce_deadline_notice_minutes(10**18), 30)
        self.assertEqual(
            coerce_deadline_notice_minutes(MAX_DEADLINE_NOTICE_MINUTES + 1), 30
        )

    def test_helper_defaults_invalid_and_non_positive_values(self) -> None:
        self.assertEqual(coerce_deadline_notice_minutes("not-a-number"), 30)
        self.assertEqual(coerce_deadline_notice_minutes(0), 30)
        self.assertEqual(coerce_deadline_notice_minutes(-5), 30)

    def test_helper_keeps_in_range_value(self) -> None:
        self.assertEqual(coerce_deadline_notice_minutes(45), 45)

    def test_settings_view_uses_the_same_normalization(self) -> None:
        view = _settings_view(_settings(10**18))

        self.assertEqual(
            view.deadline_notice_minutes,
            coerce_deadline_notice_minutes(10**18),
        )

    def test_settings_view_normalizes_invalid_value_to_default(self) -> None:
        view = _settings_view(_settings("not-a-number"))

        self.assertEqual(view.deadline_notice_minutes, 30)


if __name__ == "__main__":
    unittest.main()
